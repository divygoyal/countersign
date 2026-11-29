"""Where mail comes in and where alerts go out: the state behind the dashboard's Connections page.

Secrets never live here. A bot token or an app password stays in the environment (.env)
and is never written to disk by the agent, sent to the browser, or put in the trace. This
module keeps only what a link produced: which Telegram chat is the owner's, and which
Gmail message was the last one taken. That goes in `<home>/connections.json`.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any


class ConnectionStore:
    """A small JSON file, written atomically. One entry per connector."""

    def __init__(self, home: Path):
        self.path = Path(home) / "connections.json"
        self._lock = threading.Lock()
        try:
            self._data: dict[str, dict] = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._data = {}

    def get(self, name: str) -> dict:
        with self._lock:
            return dict(self._data.get(name) or {})

    def put(self, name: str, **values: Any) -> None:
        with self._lock:
            self._data.setdefault(name, {}).update(values)
            self._save()

    def clear(self, name: str) -> None:
        with self._lock:
            if self._data.pop(name, None) is not None:
                self._save()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(self._data, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)


def mask(address: str) -> str:
    """Enough of an address to recognise it, not enough to copy it off a screenshot."""
    name, _, domain = address.partition("@")
    return f"{name[:2]}•••@{domain}" if domain else "•••"


class Connections:
    """What the dashboard asks about and acts on. The connectors themselves are optional."""

    def __init__(self, rules, smtp_port: int, purpose: str):
        self.rules, self.smtp_port, self.purpose = rules, smtp_port, purpose
        self.bot = None      # telegram.TelegramBot, when a token is set
        self.gmail = None    # gmail.GmailIntake, in `serve` when an address and app password are set

    def status(self) -> dict:
        from . import gmail, phone, telegram

        tg: dict[str, Any] = {"configured": telegram.token() is not None, "state": "off"}
        if self.bot is not None:
            b = self.bot
            tg.update(state="linked" if b.linked else "waiting" if b.username else "error" if b.error else "starting",
                      bot=b.username, link_url=b.link_url(), detail=b.problem())
        gm: dict[str, Any] = {"configured": gmail.configured() is not None, "state": "off"}
        if gm["configured"]:
            gm["address"] = mask(gmail.configured()[0])
            gm["state"] = "serve-only"  # read in always-on mode only: a scripted demo night has its own nine emails
        if self.gmail is not None:
            g = self.gmail
            gm.update(state=g.state, detail=g.detail, taken=g.taken, checked=g.checked)
        return {"live": True, "purpose": self.purpose,
                "inbox": {"address": self.rules.ap_mailbox, "smtp_port": self.smtp_port},
                "telegram": tg, "gmail": gm, "ntfy": {"configured": phone.topic() is not None}}

    async def telegram_test(self) -> bool:
        if self.bot is None or not self.bot.linked:
            return False
        return await self.bot.send("Test alert from Countersign",
                                   "If you can read this, alerts will reach you here. Nothing was paid or changed.")

    def telegram_unlink(self) -> bool:
        if self.bot is None or not self.bot.linked:
            return False
        self.bot.unlink()
        return True


def static_status() -> dict:
    """For a replay of a recorded night: there is no agent, so only say what is set up on this machine."""
    from . import gmail, phone, telegram

    g = gmail.configured()
    return {"live": False, "purpose": "replay", "inbox": None,
            "telegram": {"configured": telegram.token() is not None, "state": "replay"},
            "gmail": {"configured": g is not None, "state": "replay", **({"address": mask(g[0])} if g else {})},
            "ntfy": {"configured": phone.topic() is not None}}
