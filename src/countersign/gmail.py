"""Read-only intake from a real Gmail inbox, over IMAP. Used by `countersign serve`.

Set GMAIL_ADDRESS and GMAIL_APP_PASSWORD (an app password, not the account's password).
New mail is copied into the same inbox the SMTP server feeds, and from there it is handled
like any other message: X-ray, Reader, checks, Clerk, gate.

What this connector can and can't do:
  * It opens the mailbox read-only (IMAP EXAMINE) and fetches with BODY.PEEK. It never
    marks, moves, deletes or sends. What it has already taken is remembered on this
    machine, by UID.
  * It starts from now. Mail that was already in the inbox when it first connected is
    not the agent's to act on.
  * Replies still go to the sandbox outbox only. Nothing is ever sent from the Gmail account.
  * A sender can write any header they like, including a fake "authentication passed".
    Only the verdict Gmail itself stamped on the message is kept (see keep_only_gmails_verdict).

Use a mailbox made for this. Whatever arrives in it is read by the model provider you chose.
"""

from __future__ import annotations

import asyncio
import imaplib
import os
import re
import ssl
import time
from email import policy
from email.parser import BytesParser
from email.utils import parseaddr
from typing import Callable

from .connections import ConnectionStore
from .runtime import Runtime
from .services.mailbox import MailStore

HOST = "imap.gmail.com"
MAX_BYTES = 8 * 1024 * 1024  # larger messages are skipped and reported, not read
PER_POLL = 10
_SIZE = re.compile(rb"RFC822\.SIZE (\d+)")


def configured() -> tuple[str, str] | None:
    """(address, app password) if both are set. Google shows app passwords in groups of four; spaces are dropped."""
    addr = os.environ.get("GMAIL_ADDRESS", "").strip()
    pw = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()
    return (addr, pw) if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", addr) and len(pw) >= 16 else None


def keep_only_gmails_verdict(raw: bytes) -> bytes:
    """Drop every Authentication-Results header except the one Gmail added.

    Gmail stamps its verdict (SPF, DKIM, DMARC) at the very top of a delivered message, as
    `Authentication-Results: mx.google.com; ...`. Any such header lower down came with the
    message, so the sender wrote it. Keep the first one if it is Gmail's; drop all the rest.
    """
    cut = min((i for i in (raw.find(b"\r\n\r\n"), raw.find(b"\n\n")) if i >= 0), default=-1)
    if cut < 0:
        return raw
    head, rest = raw[:cut], raw[cut:]
    fields: list[list[bytes]] = []
    for line in head.split(b"\n"):
        if line[:1] in (b" ", b"\t") and fields:
            fields[-1].append(line)   # a folded continuation of the field above
        else:
            fields.append([line])
    kept, first = [], True
    for f in fields:
        name, _, value = f[0].partition(b":")
        if name.strip().lower() == b"authentication-results":
            if first and value.strip().lower().startswith(b"mx.google.com;"):
                kept.append(f)
            first = False
            continue
        kept.append(f)
    return b"\n".join(b"\n".join(f) for f in kept) + rest


def _plain(e: BaseException) -> str:
    """A mailbox error in words for the Connections page. Never contains the password."""
    text = str(e)
    if "AUTHENTICATIONFAILED" in text or "Invalid credentials" in text:
        return "Gmail refused the sign-in. Check the address, and use an app password, not the account password."
    if "Application-specific password required" in text:
        return "Gmail wants an app password here, not the account password."
    if isinstance(e, ssl.SSLError):
        return ("The secure connection to Gmail was refused before sign-in. A company firewall or a security agent on "
                "this machine can do that. Run the agent on a machine that can reach Gmail's mail server.")
    if isinstance(e, (OSError, TimeoutError)):
        return f"Can't reach Gmail right now ({type(e).__name__})."
    return f"Gmail said no ({type(e).__name__})."


def _num(response: tuple) -> int | None:
    try:
        return int(response[1][0])
    except (TypeError, ValueError, IndexError):
        return None


class GmailIntake:
    def __init__(self, rt: Runtime, state: ConnectionStore, mail: MailStore, address: str, password: str, *,
                 connect: Callable[[], imaplib.IMAP4] | None = None, interval: float = 10.0):
        self.rt, self.store, self.mail, self.address, self._password = rt, state, mail, address, password
        self._connect = connect or (lambda: imaplib.IMAP4_SSL(HOST, 993, timeout=20))  # tests pass a fake mailbox
        self.interval = interval
        self.state, self.detail, self.taken, self.checked = "connecting", "", 0, None
        rt.egress.add_secret(password)  # the spaced form in .env is already known to the guard; this is the form we send

    async def run(self) -> None:
        """Poll until cancelled. Never raises: a mailbox problem must not stop the agent."""
        if not self.rt.egress.check_host(f"imaps://{HOST}").allowed:
            self.state, self.detail = "error", f"{HOST} is not on the egress allowlist"
            return
        while True:
            try:
                await self.poll()
                await asyncio.sleep(self.interval)
            except asyncio.CancelledError:
                return

    async def poll(self) -> int:
        """One look at the mailbox. Returns how many messages were taken."""
        rt, took = self.rt, 0
        if rt.control.killed:
            return 0
        try:
            new = await asyncio.to_thread(self._fetch_new)
        except Exception as e:
            why = _plain(e)
            if (self.state, self.detail) != ("error", why):
                rt.trace.emit("gmail.error", why=why)
            self.state, self.detail = "error", why
            self.checked = time.time()
            return 0
        if self.state != "connected":
            rt.trace.emit("gmail.connected", mailbox="INBOX", access="read-only")
        self.state, self.detail = "connected", ""
        for uid, raw in new:
            if raw is None:
                rt.trace.emit("gmail.skipped", why=f"a message over {MAX_BYTES // (1024 * 1024)} MB")
            else:
                head = BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
                sender = parseaddr(str(head.get("From", "")))[1] or "unknown@unknown.invalid"
                mid = self.mail.add(sender, [rt.rules.ap_mailbox], keep_only_gmails_verdict(raw))
                rt.trace.emit("gmail.taken", mail_id=mid, bytes=len(raw))
                self.taken += 1
                took += 1
            self.store.put("gmail", last_uid=uid)  # after each one: a crash never takes a message twice
        self.checked = time.time()
        return took

    def _fetch_new(self) -> list[tuple[int, bytes | None]]:
        """Blocking IMAP, run in a thread. Read-only from the first command to the last."""
        box = self._connect()
        try:
            box.login(self.address, self._password)
            typ, _ = box.select("INBOX", readonly=True)  # EXAMINE: this session cannot change the mailbox
            if typ != "OK":
                raise RuntimeError("could not open INBOX")
            validity, uidnext = _num(box.response("UIDVALIDITY")), _num(box.response("UIDNEXT"))
            st = self.store.get("gmail")
            if st.get("address") != self.address or st.get("uidvalidity") != validity or "last_uid" not in st:
                if uidnext is None:
                    _, data = box.uid("SEARCH", None, "ALL")
                    uidnext = max((int(x) for x in (data[0] or b"").split()), default=0) + 1
                self.store.clear("gmail")
                self.store.put("gmail", address=self.address, uidvalidity=validity, last_uid=uidnext - 1)
                return []  # first contact: start from now
            last = int(st["last_uid"])
            _, data = box.uid("SEARCH", None, f"UID {last + 1}:*")
            uids = sorted(u for u in (int(x) for x in (data[0] or b"").split()) if u > last)[:PER_POLL]
            out: list[tuple[int, bytes | None]] = []
            for uid in uids:
                _, d = box.uid("FETCH", str(uid), "(RFC822.SIZE)")
                m = _SIZE.search(b" ".join(x if isinstance(x, bytes) else x[0] for x in d if x))
                if m and int(m.group(1)) > MAX_BYTES:
                    out.append((uid, None))
                    continue
                _, d = box.uid("FETCH", str(uid), "(BODY.PEEK[])")
                raw = next((part[1] for part in d if isinstance(part, tuple)), None)
                if raw:
                    out.append((uid, bytes(raw)))
            return out
        finally:
            try:
                box.logout()
            except Exception:
                pass
