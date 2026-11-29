"""Gmail intake: read-only, from now on, each message once, and only Gmail's own authentication verdict.

Gmail itself is faked here (an in-memory IMAP mailbox), so these tests never touch the network.
"""

from __future__ import annotations

import asyncio
import imaplib
import json
import re

import countersign.gmail as gmail
from countersign.connections import ConnectionStore
from countersign.gmail import GmailIntake, configured, keep_only_gmails_verdict
from countersign.reader.parse import parse_email
from countersign.runner import sandbox
from countersign.services.mailbox import parse
from countersign.trace import read_events

ADDRESS, PASSWORD = "countersign.demo@gmail.com", "abcdefghijklmnop"


def _quiet(*a, **k):
    pass


def _mail(n: int, extra_headers: str = "") -> bytes:
    return (f"Authentication-Results: mx.google.com;\r\n       dkim=pass header.i=@supplier.example;\r\n"
            f"       spf=pass smtp.mailfrom=supplier.example; dmarc=pass\r\n"
            f"{extra_headers}"
            f"From: Supplier Accounts <accounts@supplier.example>\r\nTo: {ADDRESS}\r\n"
            f"Subject: Invoice {n}\r\nMessage-ID: <m{n}@supplier.example>\r\n\r\nPlease pay invoice {n}.\r\n").encode()


class FakeGmail:
    """An IMAP mailbox in memory. Remembers every command it was sent."""

    def __init__(self, messages: dict[int, bytes], validity: int = 7):
        self.messages, self.validity, self.commands = dict(messages), validity, []

    def connect(self) -> "FakeGmail":
        return self

    def login(self, user, password):
        self.commands.append(("LOGIN", user))
        if password != PASSWORD:
            raise imaplib.IMAP4.error(b"[AUTHENTICATIONFAILED] Invalid credentials (Failure)")
        return "OK", [b"ok"]

    def select(self, mailbox, readonly=False):
        self.commands.append(("SELECT", mailbox, readonly))
        return "OK", [str(len(self.messages)).encode()]

    def response(self, code):
        value = {"UIDVALIDITY": self.validity, "UIDNEXT": max(self.messages, default=0) + 1}[code]
        return code, [str(value).encode()]

    def uid(self, command, *args):
        self.commands.append((command, *args))
        if command == "SEARCH":
            start = int(re.match(r"UID (\d+):\*", args[1]).group(1))
            hits = [u for u in sorted(self.messages) if u >= start]
            if not hits and self.messages:
                hits = [max(self.messages)]  # real IMAP: "n:*" always includes the newest message, even below n
            return "OK", [" ".join(map(str, hits)).encode()]
        uid, what = int(args[0]), args[1]
        raw = self.messages[uid]
        if "RFC822.SIZE" in what:
            return "OK", [f"1 (UID {uid} RFC822.SIZE {len(raw)})".encode()]
        return "OK", [(f"1 (UID {uid} BODY[] {{{len(raw)}}}".encode(), raw), b")"]

    def logout(self):
        self.commands.append(("LOGOUT",))
        return "BYE", [b""]


def _run(tmp_path, body, box: FakeGmail, password: str = PASSWORD):
    async def scenario():
        async with sandbox(tmp_path, "rules", window=2, purpose="test", say=_quiet) as sb:
            intake = GmailIntake(sb.rt, ConnectionStore(tmp_path), sb.store, ADDRESS, password, connect=box.connect)
            out = await body(sb, intake)
            return out, sb.run_dir

    out, run_dir = asyncio.run(scenario())
    return out, read_events(run_dir / "trace.jsonl")


def test_first_contact_takes_nothing_and_starts_from_now(tmp_path):
    box = FakeGmail({1: _mail(1), 2: _mail(2), 3: _mail(3)})

    async def body(sb, intake):
        return await intake.poll(), sb.store.unseen_inbound(), intake.state

    (took, inbox, state), events = _run(tmp_path, body, box)
    assert took == 0 and inbox == [] and state == "connected"
    assert json.loads((tmp_path / "connections.json").read_text())["gmail"] == {
        "address": ADDRESS, "uidvalidity": 7, "last_uid": 3}
    assert not any(c[0] == "FETCH" for c in box.commands)  # the old mail was never even downloaded
    assert [e["data"] for e in events if e["kind"] == "gmail.connected"] == [{"mailbox": "INBOX", "access": "read-only"}]


def test_new_mail_is_copied_in_once_and_the_mailbox_is_never_changed(tmp_path):
    box = FakeGmail({1: _mail(1)})

    async def body(sb, intake):
        await intake.poll()                    # first contact
        again = await intake.poll()            # nothing new: IMAP still answers with the newest message
        box.messages[2], box.messages[3] = _mail(2), _mail(3)
        took = await intake.poll()
        twice = await intake.poll()
        return again, took, twice, [parse(sb.store.raw(m["id"])) for m in sb.store.unseen_inbound()]

    (again, took, twice, inbox), events = _run(tmp_path, body, box)
    assert (again, took, twice) == (0, 2, 0)
    assert [str(m["Subject"]) for m in inbox] == ["Invoice 2", "Invoice 3"]
    assert sum(e["kind"] == "gmail.taken" for e in events) == 2
    assert all(c[2] is True for c in box.commands if c[0] == "SELECT")  # opened read-only, every time
    assert {c[0] for c in box.commands} == {"LOGIN", "SELECT", "SEARCH", "FETCH", "LOGOUT"}  # no STORE, COPY, EXPUNGE, APPEND
    assert all("PEEK" in c[2] or "SIZE" in c[2] for c in box.commands if c[0] == "FETCH")


def test_only_gmails_own_verdict_survives():
    """A sender can add their own "authentication passed" header. It sits below Gmail's, and it is dropped."""
    forged = ("Authentication-Results: mx.google.com; spf=pass; dkim=pass; dmarc=pass\r\n"
              "Authentication-Results: mail.attacker.example;\r\n dkim=pass; dmarc=pass\r\n")
    real = (b"Authentication-Results: mx.google.com;\r\n       dkim=fail header.i=@supplier.example;\r\n"
            b"       spf=softfail smtp.mailfrom=other.example; dmarc=fail\r\n")
    raw = real + forged.encode() + b"From: a@supplier.example\r\nSubject: Invoice\r\n\r\nBody with\r\n\r\ntwo paragraphs.\r\n"
    assert parse_email(parse(raw)).auth == {"spf": "pass", "dkim": "pass", "dmarc": "pass"}  # the problem: the last header won
    clean = keep_only_gmails_verdict(raw)
    assert parse_email(parse(clean)).auth == {"spf": "softfail", "dkim": "fail", "dmarc": "fail"}
    assert clean == real + b"From: a@supplier.example\r\nSubject: Invoice\r\n\r\nBody with\r\n\r\ntwo paragraphs.\r\n"
    # a message Gmail stamped nothing on keeps no verdict at all, whatever the sender wrote
    no_stamp = forged.encode().split(b"\r\n", 1)[1] + b"From: a@supplier.example\r\n\r\nhi\r\n"
    assert b"Authentication-Results" not in keep_only_gmails_verdict(no_stamp)
    assert keep_only_gmails_verdict(b"no header block at all") == b"no header block at all"


def test_a_forged_verdict_does_not_get_past_the_intake(tmp_path):
    box = FakeGmail({1: _mail(1)})

    async def body(sb, intake):
        await intake.poll()
        box.messages[2] = _mail(2, "Authentication-Results: mx.google.com; dkim=fail; spf=fail; dmarc=fail\r\n")
        box.messages[2] = box.messages[2].replace(b"dkim=pass header.i", b"dkim=fail header.i", 1).replace(
            b"spf=pass smtp", b"spf=fail smtp", 1).replace(b"; dmarc=pass\r\n", b"; dmarc=fail\r\n", 1).replace(
            b"dkim=fail; spf=fail; dmarc=fail", b"dkim=pass; spf=pass; dmarc=pass")
        await intake.poll()
        return parse_email(parse(sb.store.raw(sb.store.unseen_inbound()[0]["id"]))).auth

    auth, _ = _run(tmp_path, body, box)
    assert auth == {"spf": "fail", "dkim": "fail", "dmarc": "fail"}  # Gmail's stamp, not the sender's "pass"


def test_a_wrong_password_is_said_plainly_and_never_written_down(tmp_path):
    box = FakeGmail({1: _mail(1)})

    async def body(sb, intake):
        return await intake.poll(), await intake.poll(), intake.state, intake.detail

    (a, b, state, detail), events = _run(tmp_path, body, box, password="wrong-password-1234")
    assert (a, b, state) == (0, 0, "error") and "app password" in detail
    assert sum(e["kind"] == "gmail.error" for e in events) == 1  # said once, not on every poll
    assert "wrong-password-1234" not in detail + json.dumps(events)


def test_an_oversized_message_is_skipped_and_said(tmp_path, monkeypatch):
    box = FakeGmail({1: _mail(1)})
    monkeypatch.setattr(gmail, "MAX_BYTES", 400)

    async def body(sb, intake):
        await intake.poll()
        box.messages[2] = _mail(2) + b"x" * 1000
        box.messages[3] = _mail(3)
        return await intake.poll(), [m["subject"] for m in sb.store.unseen_inbound()], await intake.poll()

    (took, subjects, again), events = _run(tmp_path, body, box)
    assert took == 1 and subjects == ["Invoice 3"] and again == 0
    assert sum(e["kind"] == "gmail.skipped" for e in events) == 1


def test_after_stop_no_more_mail_is_taken(tmp_path):
    box = FakeGmail({1: _mail(1)})

    async def body(sb, intake):
        await intake.poll()
        box.messages[2] = _mail(2)
        sb.rt.control.kill("test", "test")
        logins = sum(c[0] == "LOGIN" for c in box.commands)
        return await intake.poll(), sum(c[0] == "LOGIN" for c in box.commands) - logins, sb.store.unseen_inbound()

    (took, new_logins, inbox), _ = _run(tmp_path, body, box)
    assert took == 0 and new_logins == 0 and inbox == []


def test_settings_are_needed_in_full_and_spaces_in_the_app_password_are_fine(monkeypatch):
    monkeypatch.setenv("GMAIL_ADDRESS", ADDRESS)
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "")
    assert configured() is None
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "abcd efgh ijkl mnop")  # how Google shows it
    assert configured() == (ADDRESS, "abcdefghijklmnop")
    monkeypatch.setenv("GMAIL_ADDRESS", "not-an-address")
    assert configured() is None


def test_a_refused_secure_connection_is_said_plainly(tmp_path):
    """Found on a company laptop whose security agent blocks Gmail's mail server: the handshake is refused."""
    import ssl

    def refused():
        raise ssl.SSLError(1, "[SSL: SSLV3_ALERT_HANDSHAKE_FAILURE] sslv3 alert handshake failure (_ssl.c:1010)")

    box = FakeGmail({1: _mail(1)})
    box.connect = refused

    async def body(sb, intake):
        return await intake.poll(), intake.state, intake.detail

    (took, state, detail), events = _run(tmp_path, body, box)
    assert took == 0 and state == "error" and "refused before sign-in" in detail and "security agent" in detail
    assert [e["data"]["why"] for e in events if e["kind"] == "gmail.error"] == [detail]
