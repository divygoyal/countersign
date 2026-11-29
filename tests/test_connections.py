"""The Connections page's data: what is set up, never the secret that sets it up."""

from __future__ import annotations

import asyncio
import json

import httpx
from fastapi.testclient import TestClient

from countersign.connections import Connections, ConnectionStore, mask, static_status
from countersign.control import ControlPlane
from countersign.dashboard.app import Hub, create_dashboard
from countersign.runner import sandbox
from countersign.telegram import TelegramBot

FAKE_TOKEN = "1234567890:" + "B" * 35
APP_PASSWORD = "qwertyuiopasdfgh"


def _quiet(*a, **k):
    pass


def test_the_store_survives_a_restart_and_a_broken_file(tmp_path):
    s = ConnectionStore(tmp_path)
    s.put("telegram", chat_id=5)
    s.put("gmail", last_uid=9)
    s.put("gmail", last_uid=10)
    assert ConnectionStore(tmp_path).get("gmail") == {"last_uid": 10}
    s.clear("telegram")
    assert ConnectionStore(tmp_path).get("telegram") == {}
    (tmp_path / "connections.json").write_text("{ not json", encoding="utf-8")
    assert ConnectionStore(tmp_path).get("gmail") == {}  # starts clean instead of crashing the run


def test_addresses_are_masked():
    assert mask("countersign.demo@gmail.com") == "co•••@gmail.com"
    assert mask("nonsense") == "•••"


def test_a_replay_says_what_is_set_up_and_nothing_secret(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", FAKE_TOKEN)
    monkeypatch.setenv("GMAIL_ADDRESS", "countersign.demo@gmail.com")
    monkeypatch.setenv("GMAIL_APP_PASSWORD", APP_PASSWORD)
    client = TestClient(create_dashboard(Hub(), ControlPlane(tmp_path)))  # no agent: a replay
    body = client.get("/api/connections").json()
    assert body == static_status()
    assert body["live"] is False and body["telegram"] == {"configured": True, "state": "replay"}
    assert body["gmail"] == {"configured": True, "state": "replay", "address": "co•••@gmail.com"}
    text = json.dumps(body)
    assert FAKE_TOKEN not in text and APP_PASSWORD not in text and "countersign.demo" not in text
    assert client.post("/api/connections/telegram/test", json={}).status_code == 409
    assert client.post("/api/connections/telegram/unlink", json={}).status_code == 409


def test_nothing_set_up_reads_as_off(tmp_path):
    body = TestClient(create_dashboard(Hub(), ControlPlane(tmp_path))).get("/api/connections").json()
    assert body["telegram"] == {"configured": False, "state": "replay"} and body["gmail"]["configured"] is False


def test_a_live_run_reports_each_step_of_linking_and_can_test_and_unlink(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", FAKE_TOKEN)
    sent = []

    def fake_telegram(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        sent.append((method, json.loads(request.content or b"{}")))
        return httpx.Response(200, json={"ok": True, "result": {"username": "countersign_test_bot"} if method == "getMe" else {}})

    async def scenario():
        async with sandbox(tmp_path, "rules", window=2, purpose="test", say=_quiet) as sb:
            conn = Connections(sb.rt.rules, sb.smtp_port, "demo")
            conn.bot = TelegramBot(sb.rt, FAKE_TOKEN, ConnectionStore(tmp_path), transport=httpx.MockTransport(fake_telegram))
            before = conn.status()["telegram"]
            await conn.bot.identify()
            waiting = conn.status()["telegram"]
            assert await conn.telegram_test() is False  # nobody to send it to yet
            await conn.bot.handle({"message": {"chat": {"id": 42, "type": "private"}, "text": f"/start {conn.bot.code}"}})
            linked = conn.status()
            tested = await conn.telegram_test()
            unlinked = conn.telegram_unlink()
            return before, waiting, linked, tested, unlinked, conn.status()["telegram"], conn.telegram_unlink()

    before, waiting, linked, tested, unlinked, after, again = asyncio.run(scenario())
    assert before["state"] == "starting" and before["link_url"] is None
    assert waiting["state"] == "waiting" and waiting["link_url"].startswith("https://t.me/countersign_test_bot?start=")
    assert linked["telegram"]["state"] == "linked" and linked["telegram"]["link_url"] is None
    assert linked["live"] is True and linked["inbox"]["address"] == "ap@cobblelane.test"
    assert tested is True and sent[-1][0] == "sendMessage" and sent[-1][1]["chat_id"] == 42
    assert unlinked is True and again is False
    assert after["state"] == "waiting" and after["link_url"] != waiting["link_url"]  # a fresh code after unlinking
    assert FAKE_TOKEN not in json.dumps([before, waiting, linked, after])


def test_always_on_mode_can_run_for_a_set_time_and_stop_cleanly(tmp_path):
    """`serve --for N`: used by the live connector run, where nobody is there to press Ctrl+C."""
    from countersign.runner import run_serve

    said: list[str] = []
    result = asyncio.run(run_serve(tmp_path, "rules", window=2, run_for=1.5, say=said.append, wait_for_telegram=0.2))
    assert result["status"] == "completed" and result["trace_ok"] is True
    assert any("TELEGRAM_BOT_TOKEN isn't set" in line for line in said)  # asked to wait for a link, with no bot to link
