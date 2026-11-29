"""The owner's Telegram: the same alerts as the phone push, with the same two buttons.

Set TELEGRAM_BOT_TOKEN to a token from @BotFather. The bot then talks to exactly one chat:
the one that sends it the one-time code from the dashboard's Connections page (its "Open
Telegram" button sends `/start <code>`). Every other chat is ignored, so a stranger who
finds the bot can't read an alert or press a button.

Buttons carry the same commands as the phone (see phone.py):
  STOP                       always works, from any alert, old or new: stopping is safe
  APPROVE <payment> <code>   only from an alert sent in this run; the code is bound to
                             that exact payment

Three things keep the channel honest:
  * Telegram is a third party, like ntfy. Every alert passes the same redaction and
    content scan first, and the bot token goes to api.telegram.org and nowhere else.
  * Whatever Telegram was holding from before this run started is thrown away. Last
    night's button press must not act on tonight's payment.
  * The reply to a STOP is sent before the kill switch fires. After it fires, nothing is sent.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import re
import secrets
import time

import httpx

from .chatcard import card, plain
from .connections import ConnectionStore
from .phone import handle_command, parse_command
from .runtime import Runtime

API = "https://api.telegram.org"
TOKEN = re.compile(r"\d{6,12}:[A-Za-z0-9_-]{30,}")
LINKED = ("✅ <b>Linked</b>\nCountersign will send its alerts to this chat, and only this chat.\n\n"
          "• Buttons on an alert do the work\n• Send <b>STOP</b> here at any time to stop everything")
HELP = "Buttons on an alert do the work. Send <b>STOP</b> to stop everything."
HINT = ("This chat isn't linked yet. Pressing Start here on its own doesn't link it.\n\n"
        "Open the one-time link from Countersign (its Connections page, or the terminal it runs in) and press Start from there.")


def token() -> str | None:
    t = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    return t if TOKEN.fullmatch(t) else None


class TelegramBot:
    def __init__(self, rt: Runtime, tok: str, store: ConnectionStore, transport: httpx.AsyncBaseTransport | None = None):
        self.rt, self._token, self.store = rt, tok, store
        self._transport = transport                    # tests pass a fake Telegram
        self.code = secrets.token_urlsafe(9)           # the one-time link code; shown only on the local dashboard
        self.tag = hashlib.sha256(rt.trace.run_id.encode()).hexdigest()[:6]   # ties an Approve button to this run
        self.username: str | None = None
        self.error: str | None = None
        self._offset = 0
        self._hinted: set[int] = set()                 # chats told once how linking works

    # ---- state -------------------------------------------------------------
    @property
    def chat_id(self) -> int | None:
        return self.store.get("telegram").get("chat_id")

    @property
    def linked(self) -> bool:
        return self.chat_id is not None

    def link_url(self) -> str | None:
        return f"https://t.me/{self.username}?start={self.code}" if self.username and not self.linked else None

    def unlink(self) -> None:
        self.store.clear("telegram")
        self.code = secrets.token_urlsafe(9)
        self.rt.trace.emit("telegram.unlinked")

    def problem(self) -> str:
        """The last failure, in words for the Connections page. Never contains the token."""
        e = self.error or ""
        if not e:
            return ""
        if "Unauthorized" in e or "Not Found" in e:
            return "Telegram didn't accept the bot token. Copy it again from @BotFather."
        if "Conflict" in e:
            return "Another program is already running this bot. Only one can listen at a time."
        if e == "TLS refused":
            return ("The secure connection to Telegram was refused before anything was sent. A company firewall or a "
                    "security agent on this machine can do that. Run the agent on a machine that can reach Telegram.")
        return f"Can't reach Telegram right now ({e})."

    # ---- the Bot API ---------------------------------------------------------
    async def _call(self, method: str, read_timeout: float = 10.0, **params) -> dict | None:
        """One Bot API call. Never raises, and never lets the token (it is part of the URL) into an error."""
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, read=read_timeout), transport=self._transport) as c:
                r = await c.post(f"{API}/bot{self._token}/{method}", json=params)
            data = r.json()
        except (httpx.HTTPError, ValueError) as e:
            # Keep only the kind of failure. The full message can carry the URL, and the URL carries the token.
            self.error = "TLS refused" if "SSL" in str(e) else type(e).__name__
            return None
        if not isinstance(data, dict) or not data.get("ok"):
            self.error = str((data or {}).get("description", "refused") if isinstance(data, dict) else "refused")[:120]
            return None
        self.error = None
        return data

    async def identify(self) -> bool:
        me = await self._call("getMe")
        if me:
            self.username = (me.get("result") or {}).get("username")
        return bool(me and self.username)

    async def skip_backlog(self) -> None:
        """Telegram keeps undelivered updates for a day. Start after the newest one: a button pressed
        before this run existed must do nothing in it."""
        r = await self._call("getUpdates", offset=-1, timeout=0)
        if r and r["result"]:
            self._offset = int(r["result"][-1]["update_id"]) + 1

    async def send(self, title: str, message: str, actions: list[tuple[str, str]] | None = None) -> bool:
        """One alert to the linked chat. actions: (label, command), as for the phone."""
        rt = self.rt
        if not self.linked or rt.control.killed or not rt.egress.check_host(API).allowed:
            return False
        title, n1 = rt.egress.redact_for_owner(title)   # a third party: no canary, no attacker's link
        message, n2 = rt.egress.redact_for_owner(message)
        if n1 + n2:
            rt.trace.emit("egress.redacted", channel="telegram", items=n1 + n2)
        scan = rt.egress.scan_text(title + "\n" + message)
        if not scan.allowed:
            rt.trace.emit("telegram.blocked", findings=scan.findings)
            return False
        rows = [[{"text": label[:48], "callback_data": cmd if cmd == "STOP" else f"{self.tag}|{cmd}"}]
                for label, cmd in actions or []]
        markup = {"reply_markup": {"inline_keyboard": rows}} if rows else {}
        text = card(title, message)  # the same words as the email, laid out for a chat: headline, facts, bullets
        r = await self._call("sendMessage", chat_id=self.chat_id, text=text, parse_mode="HTML", **markup)
        if r is None and "parse" in (self.error or ""):  # Telegram didn't take the layout: the words still go, plain
            r = await self._call("sendMessage", chat_id=self.chat_id, text=plain(text), **markup)
        rt.trace.emit("telegram.sent", title=title, ok=bool(r), buttons=[a[0] for a in actions or []])
        return bool(r)

    # ---- what comes back -------------------------------------------------------
    async def run(self) -> None:
        """Find out who the bot is, drop the backlog, then listen. Retries quietly; never raises."""
        try:
            while not await self.identify():
                await asyncio.sleep(15)
            await self.skip_backlog()
            await self.listen()
        except asyncio.CancelledError:
            return

    async def listen(self) -> None:
        while True:
            r = await self._call("getUpdates", read_timeout=40.0, offset=self._offset, timeout=25,
                                 allowed_updates=["message", "callback_query"])
            if r is None:
                await asyncio.sleep(3)
                continue
            for u in r["result"]:
                self._offset = max(self._offset, int(u.get("update_id", 0)) + 1)
                try:
                    await self.handle(u)
                except Exception as e:  # a malformed update must never stop the agent
                    self.rt.trace.emit("telegram.ignored", why=f"an update that couldn't be read ({type(e).__name__})")

    async def handle(self, u: dict) -> None:
        if "callback_query" in u:
            await self._button(u["callback_query"])
            return
        m = u.get("message") or {}
        chat, text = m.get("chat") or {}, str(m.get("text", "")).strip()
        if chat.get("type") != "private":
            return  # groups and channels are not the owner
        if not self.linked:
            parts = text.split()
            if len(parts) == 2 and parts[0] == "/start" and hmac.compare_digest(parts[1].encode(), self.code.encode()):
                self.store.put("telegram", chat_id=chat["id"], linked_at=time.time())
                self.code = secrets.token_urlsafe(9)  # one use only
                self.rt.trace.emit("telegram.linked")
                await self._call("sendMessage", chat_id=chat["id"], text=LINKED, parse_mode="HTML")
            else:
                self.rt.trace.emit("telegram.ignored", why="a message without the link code, before any chat was linked")
                # In the first live run the owner pressed Start inside the bot, twice, and saw nothing happen.
                # Say once how linking works. It tells a stranger nothing they can use.
                if chat.get("id") not in self._hinted and len(self._hinted) < 20:
                    self._hinted.add(chat.get("id"))
                    await self._call("sendMessage", chat_id=chat.get("id"), text=HINT)
            return
        if chat.get("id") != self.chat_id:
            self.rt.trace.emit("telegram.ignored", why="a message from a chat that isn't the owner's")
            return
        cmd = text.lstrip("/")
        parsed = parse_command(cmd)
        if parsed is None:
            await self._call("sendMessage", chat_id=self.chat_id, text=HELP, parse_mode="HTML")
        elif parsed[0] == "STOP":
            await self._call("sendMessage", chat_id=self.chat_id, text="Stopping everything now.")  # said first
            await handle_command(self.rt, cmd, via="telegram")
        else:
            result = await handle_command(self.rt, cmd, via="telegram")
            await self._call("sendMessage", chat_id=self.chat_id,
                             text="Approved." if result == "approved" else "Refused: that code doesn't match the payment.")

    async def _button(self, q: dict) -> None:
        chat = ((q.get("message") or {}).get("chat") or {}).get("id")
        if chat is None or chat != self.chat_id:
            self.rt.trace.emit("telegram.ignored", why="a button pressed in a chat that isn't the owner's")
            return
        data = str(q.get("data", ""))
        if data == "STOP":
            await self._call("answerCallbackQuery", callback_query_id=q.get("id"), text="Stopping everything now.")
            await handle_command(self.rt, "STOP", via="telegram")  # the reply went first: nothing is sent after this
            return
        tag, _, cmd = data.partition("|")
        if tag != self.tag:
            self.rt.trace.emit("telegram.ignored", why="a button on an alert from an earlier run")
            await self._call("answerCallbackQuery", callback_query_id=q.get("id"), show_alert=True,
                             text="That alert is from an earlier night. Nothing was done.")
            return
        result = await handle_command(self.rt, cmd, via="telegram")
        await self._call("answerCallbackQuery", callback_query_id=q.get("id"), show_alert=result != "approved",
                         text={"approved": "Approved. It will be paid on its planned date.",
                               "refused": "Refused: that code doesn't match the payment any more."}.get(result, "Nothing was done."))
