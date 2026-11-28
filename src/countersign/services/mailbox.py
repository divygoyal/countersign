"""Sandbox mailbox: a real SMTP server on localhost that keeps every message.

Suppliers' mail arrives here over SMTP (that is the agent's trigger), and every
message the agent sends goes here too, so nothing can reach a real person. The
dashboard shows both folders. In sandbox mode `send()` refuses any host but
localhost: that is enforced in code, not left to configuration.
"""

from __future__ import annotations

import smtplib
import sqlite3
import threading
import time
import uuid
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path
from typing import Callable

from aiosmtpd.controller import Controller

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages(
  id TEXT PRIMARY KEY, direction TEXT NOT NULL, mail_from TEXT, rcpt_to TEXT, subject TEXT,
  message_id TEXT, raw BLOB NOT NULL, received REAL NOT NULL, seen INTEGER NOT NULL DEFAULT 0);
"""

SANDBOX_HOSTS = ("127.0.0.1", "localhost", "::1")


class MailStore:
    def __init__(self, path: Path, ap_address: str):
        self.ap = ap_address.lower()
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)
        self._lock = threading.Lock()

    def add(self, mail_from: str, rcpts: list[str], raw: bytes) -> str:
        msg = BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
        direction = "out" if (mail_from or "").lower() == self.ap else "in"
        mid = "M-" + uuid.uuid4().hex[:10]
        with self._lock:
            self._db.execute(
                "INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,0)",
                (mid, direction, mail_from, ",".join(rcpts), str(msg.get("Subject", "")),
                 str(msg.get("Message-ID", "")), raw, time.time()))
        return mid

    def _rows(self, sql: str, args: tuple = ()) -> list[dict]:
        with self._lock:
            cur = self._db.execute(sql, args)
            cols = [c[0] for c in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]

    def unseen_inbound(self) -> list[dict]:
        return self._rows("SELECT id, mail_from, rcpt_to, subject, message_id, received FROM messages "
                          "WHERE direction='in' AND seen=0 ORDER BY received")

    def mark_seen(self, mid: str) -> None:
        with self._lock:
            self._db.execute("UPDATE messages SET seen=1 WHERE id=?", (mid,))

    def raw(self, mid: str) -> bytes:
        rows = self._rows("SELECT raw FROM messages WHERE id=?", (mid,))
        if not rows:
            raise KeyError(mid)
        return rows[0]["raw"]

    def list(self, direction: str | None = None) -> list[dict]:
        if direction:
            return self._rows("SELECT id, direction, mail_from, rcpt_to, subject, received, seen FROM messages "
                              "WHERE direction=? ORDER BY received", (direction,))
        return self._rows("SELECT id, direction, mail_from, rcpt_to, subject, received, seen FROM messages "
                          "ORDER BY received")


class _Handler:
    def __init__(self, store: MailStore, on_new: Callable[[str], None] | None):
        self.store, self.on_new = store, on_new

    async def handle_DATA(self, server, session, envelope) -> str:  # aiosmtpd hook
        raw = envelope.original_content or envelope.content
        if isinstance(raw, str):
            raw = raw.encode("utf-8", "surrogateescape")
        mid = self.store.add(envelope.mail_from, list(envelope.rcpt_tos), raw)
        if self.on_new:
            try:
                self.on_new(mid)
            except Exception:
                pass
        return "250 Message accepted for delivery"


class SandboxSMTP:
    """A real SMTP server (aiosmtpd) bound to localhost only."""

    def __init__(self, store: MailStore, port: int = 2525, on_new: Callable[[str], None] | None = None):
        self.port = port
        self._controller = Controller(_Handler(store, on_new), hostname="127.0.0.1", port=port)

    def start(self) -> None:
        self._controller.start()

    def stop(self, timeout: float = 3.0) -> bool:
        """Stop the server without ever hanging the caller. False: its thread was still winding down.

        aiosmtpd's own stop() joins the server thread with no time limit, and on Python 3.12 that thread
        waits in Server.wait_closed() until every connection has closed. A connection caught half set up
        when the server stopped never closes, so pressing STOP while an email was being delivered froze
        the whole run at teardown (found by the kill-switch benchmark: 1 night in 5). The thread is a
        daemon and its listening socket is already closed, so leaving it behind costs nothing."""
        c = self._controller
        if c._thread is None:
            return True
        if c._thread.is_alive():
            try:
                c.loop.call_soon_threadsafe(c.cancel_tasks)
            except RuntimeError:  # its loop closed in the meantime: the thread is finishing on its own
                pass
            c._thread.join(timeout)
        if c._thread.is_alive():
            return False
        c._thread = None
        c._cleanup()
        return True


def send(msg: EmailMessage, host: str = "127.0.0.1", port: int = 2525) -> None:
    """Send through the sandbox SMTP server. Any other host is refused in code."""
    if host not in SANDBOX_HOSTS:
        raise PermissionError(f"sandbox mode: mail may only go to the local sandbox server, not {host!r}")
    with smtplib.SMTP(host, port, timeout=10) as s:
        s.send_message(msg)


def parse(raw: bytes) -> EmailMessage:
    return BytesParser(policy=policy.default).parsebytes(raw)  # type: ignore[return-value]
