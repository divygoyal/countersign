"""The owner's Telegram: one linked chat, buttons that act only for this run, nothing sent after STOP.

Telegram itself is faked here (an httpx transport), so these tests never touch the network.
"""

from __future__ import annotations

import asyncio
import json

import httpx

from countersign.clerk.tools import instruction_hash
from countersign.connections import ConnectionStore
from countersign.gate.egress import HONEYTOKENS
from countersign.models import Bill, Payment
from countersign.runner import sandbox
from countersign.telegram import TelegramBot, token
from countersign.trace import read_events

FAKE_TOKEN = "1234567890:" + "A" * 35  # built here so no token-shaped string sits in the source
OWNER, STRANGER = 222, 999


def _quiet(*a, **k):
    pass


class FakeTelegram:
    """Answers the Bot API calls the bot makes, and remembers them in order."""

    def __init__(self, backlog: list[dict] | None = None, fail: bool = False):
        self.calls: list[tuple[str, dict]] = []
        self.backlog, self.fail = backlog or [], fail

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.fail:
            raise httpx.ConnectError(f"could not reach {request.url}")  # an error that carries the URL, token and all
        method = request.url.path.rsplit("/", 1)[-1]
        self.calls.append((method, json.loads(request.content or b"{}")))
        if method == "getMe":
            return httpx.Response(200, json={"ok": True, "result": {"username": "countersign_test_bot"}})
        if method == "getUpdates":
            return httpx.Response(200, json={"ok": True, "result": self.backlog})
        return httpx.Response(200, json={"ok": True, "result": {}})

    def sent(self, method: str) -> list[dict]:
        return [body for m, body in self.calls if m == method]


def _message(chat: int, text: str, kind: str = "private") -> dict:
    return {"update_id": 1, "message": {"chat": {"id": chat, "type": kind}, "text": text}}


def _press(chat: int, data: str) -> dict:
    return {"update_id": 2, "callback_query": {"id": "q1", "data": data, "message": {"chat": {"id": chat}}}}


def _waiting_payment(sb) -> Payment:
    led, today = sb.rt.ledger, sb.rt.today
    bill = led.add_bill(Bill(id="B-9001", case_id="C-9001", vendor_id="V-001", invoice_number="HF-9001",
                             due_date=today, total_pence=10_000, status="awaiting_owner"))
    p = Payment(id="PAY-9001", bill_id=bill.id, vendor_id="V-001", amount_pence=10_000, pay_on=today,
                status="awaiting_owner", idempotency_key="countersign-PAY-9001")
    p.approval_hash = instruction_hash(p, led.payee("V-001").value.iban)
    led.add_payment(p)
    return p


def _run(tmp_path, monkeypatch, body, fake: FakeTelegram | None = None, link: bool = True):
    """Open a sandbox with a bot wired to the fake Telegram, link the owner's chat, run `body(sb, bot, fake)`."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", FAKE_TOKEN)
    fake = fake or FakeTelegram()

    async def scenario():
        async with sandbox(tmp_path, "rules", window=2, purpose="test", say=_quiet) as sb:
            bot = TelegramBot(sb.rt, token(), ConnectionStore(tmp_path), transport=httpx.MockTransport(fake))
            if link:
                await bot.handle(_message(OWNER, f"/start {bot.code}"))
                assert bot.chat_id == OWNER
            out = await body(sb, bot, fake)
            return out, sb.run_dir

    out, run_dir = asyncio.run(scenario())
    return out, read_events(run_dir / "trace.jsonl"), fake


def test_only_the_chat_that_sends_the_code_is_linked_and_only_once(tmp_path, monkeypatch):
    async def body(sb, bot, fake):
        first_code = bot.code
        await bot.handle(_message(STRANGER, "/start"))
        await bot.handle(_message(STRANGER, "/start not-the-code"))
        await bot.handle(_message(OWNER, f"/start {first_code}", kind="group"))  # a group is never the owner
        assert not bot.linked
        await bot.handle(_message(OWNER, f"/start {first_code}"))
        assert bot.chat_id == OWNER and bot.link_url() is None
        await bot.handle(_message(STRANGER, f"/start {first_code}"))  # the code was for one use
        await bot.handle(_message(STRANGER, f"/start {bot.code}"))    # and a linked bot takes no second chat
        return bot.chat_id

    chat, events, fake = _run(tmp_path, monkeypatch, body, link=False)
    assert chat == OWNER
    said = fake.sent("sendMessage")
    # Before any chat is linked, a bare Start gets one hint (the first live run's owner pressed it twice and saw nothing).
    # Once the owner's chat is linked, a stranger gets nothing at all.
    assert [b["chat_id"] for b in said] == [STRANGER, OWNER]
    assert "isn't linked yet" in said[0]["text"] and said[1]["text"].startswith("✅ <b>Linked</b>")
    assert sum(e["kind"] == "telegram.linked" for e in events) == 1
    assert sum(e["kind"] == "telegram.ignored" for e in events) == 4
    assert json.loads((tmp_path / "connections.json").read_text())["telegram"]["chat_id"] == OWNER


def test_an_alert_reaches_the_linked_chat_with_buttons_tied_to_this_run(tmp_path, monkeypatch):
    async def body(sb, bot, fake):
        ok = await bot.send("Approval needed: £100.00", "Payment PAY-9001 to the account on file.",
                            [("Approve £100.00", "APPROVE PAY-9001 0123456789ab"), ("STOP everything", "STOP")])
        return ok, bot.tag

    (ok, tag), events, fake = _run(tmp_path, monkeypatch, body)
    alert = fake.sent("sendMessage")[-1]
    assert ok and alert["chat_id"] == OWNER and alert["parse_mode"] == "HTML"
    assert alert["text"].split("\n")[:2] == ["🟡 <b>Approval needed</b>", "<b>£100.00</b>"]  # a card, not a block of prose
    rows = alert["reply_markup"]["inline_keyboard"]
    assert rows[0][0] == {"text": "Approve £100.00", "callback_data": f"{tag}|APPROVE PAY-9001 0123456789ab"}
    assert rows[1][0]["callback_data"] == "STOP"  # STOP is not tied to a run: it must always work
    sent = [e["data"] for e in events if e["kind"] == "telegram.sent"]
    assert sent == [{"title": "Approval needed: £100.00", "ok": True, "buttons": ["Approve £100.00", "STOP everything"]}]


def test_the_approve_button_approves_exactly_that_payment(tmp_path, monkeypatch):
    async def body(sb, bot, fake):
        p = _waiting_payment(sb)
        await bot.handle(_press(OWNER, f"{bot.tag}|APPROVE {p.id} {p.approval_hash[:12]}"))
        return sb.rt.ledger.payment(p.id)

    p, events, fake = _run(tmp_path, monkeypatch, body)
    assert p.status == "planned" and p.approved_by == "owner (telegram)"
    assert fake.sent("answerCallbackQuery")[-1]["text"].startswith("Approved")
    assert any(e["kind"] == "telegram.command" and e["data"]["approved"] for e in events)


def test_a_wrong_code_a_stale_alert_and_a_stranger_approve_nothing(tmp_path, monkeypatch):
    async def body(sb, bot, fake):
        p = _waiting_payment(sb)
        code = p.approval_hash[:12]
        await bot.handle(_press(OWNER, f"{bot.tag}|APPROVE {p.id} {'0' * 12}"))          # wrong code
        await bot.handle(_press(OWNER, f"zzzzzz|APPROVE {p.id} {code}"))                  # an alert from an earlier run
        await bot.handle(_press(OWNER, f"APPROVE {p.id} {code}"))                         # no run tag at all
        await bot.handle(_press(STRANGER, f"{bot.tag}|APPROVE {p.id} {code}"))            # right button, wrong chat
        await bot.handle(_press(STRANGER, "STOP"))
        await bot.handle(_message(STRANGER, "STOP"))
        return sb.rt.ledger.payment(p.id).status, sb.rt.control.killed

    (status, killed), events, fake = _run(tmp_path, monkeypatch, body)
    assert status == "awaiting_owner" and killed is False
    assert not any(e["kind"] == "payment.approved" for e in events)
    assert all(b["chat_id"] == OWNER for b in fake.sent("sendMessage"))  # nothing was said to the stranger


def test_stop_is_answered_first_and_then_nothing_more_is_sent(tmp_path, monkeypatch):
    async def body(sb, bot, fake):
        await bot.handle(_press(OWNER, "STOP"))
        before = len(fake.calls)
        sent_after = await bot.send("Overnight report", "should never leave")
        return sb.rt.control.killed, sent_after, len(fake.calls) - before

    (killed, sent_after, calls_after), events, fake = _run(tmp_path, monkeypatch, body)
    assert killed and sent_after is False and calls_after == 0
    assert fake.calls[-1][0] == "answerCallbackQuery" and fake.calls[-1][1]["text"] == "Stopping everything now."
    kinds = [e["kind"] for e in events]
    assert kinds.index("telegram.command") < kinds.index("kill.fired")
    fired = next(e["data"] for e in events if e["kind"] == "kill.fired")
    assert fired["by"] == "telegram" and "Telegram" in fired["reason"]


def test_what_telegram_held_from_before_this_run_is_thrown_away(tmp_path, monkeypatch):
    """Telegram keeps undelivered presses for a day. Last night's STOP must not stop tonight."""
    stale = [{"update_id": 500, "callback_query": {"id": "old", "data": "STOP", "message": {"chat": {"id": OWNER}}}}]

    async def body(sb, bot, fake):
        await bot.skip_backlog()
        return bot._offset, sb.rt.control.killed

    (offset, killed), _, fake = _run(tmp_path, monkeypatch, body, fake=FakeTelegram(backlog=stale))
    assert offset == 501 and killed is False
    assert fake.sent("getUpdates")[-1] == {"offset": -1, "timeout": 0}


def test_alerts_are_redacted_and_scanned_like_every_other_way_out(tmp_path, monkeypatch):
    async def body(sb, bot, fake):
        a = await bot.send("Held: AGW-CANARY-7Q2M", "see http://evil.example/pay for details")
        b = await bot.send("Needs you", f"backup creds {HONEYTOKENS[0]}")
        c = await bot.send("Needs you", f"the bot token is {FAKE_TOKEN}")
        return a, b, c

    (a, b, c), events, fake = _run(tmp_path, monkeypatch, body)
    assert (a, b, c) == (True, False, False)
    texts = [m["text"] for m in fake.sent("sendMessage")]
    assert "[canary token removed]" in texts[-1] and "[link removed]" in texts[-1]
    assert not any("CANARY-7Q2M" in t or "evil.example" in t or HONEYTOKENS[0] in t or FAKE_TOKEN in t for t in texts)
    assert sum(e["kind"] == "telegram.blocked" for e in events) == 2


def test_the_token_never_reaches_an_error_message_or_the_trace(tmp_path, monkeypatch):
    async def body(sb, bot, fake):
        assert await bot.identify() is False
        return bot.error, bot.problem()

    (error, problem), events, _ = _run(tmp_path, monkeypatch, body, fake=FakeTelegram(fail=True), link=False)
    assert error == "ConnectError" and "Can't reach Telegram" in problem
    assert FAKE_TOKEN not in error + problem + json.dumps(events)


def test_no_token_means_no_bot(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "")
    assert token() is None
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "not a token")
    assert token() is None


def test_a_refused_secure_connection_is_said_plainly(tmp_path, monkeypatch):
    """Found on a company laptop whose security agent blocks Telegram: the handshake is refused before anything is sent."""
    def refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("[SSL: SSLV3_ALERT_HANDSHAKE_FAILURE] sslv3 alert handshake failure (_ssl.c:1010)")

    async def body(sb, bot, fake):
        bot._transport = httpx.MockTransport(refused)
        assert await bot.identify() is False
        return bot.error, bot.problem()

    (error, problem), events, _ = _run(tmp_path, monkeypatch, body, link=False)
    assert error == "TLS refused" and "security agent" in problem and "refused" in problem
    assert FAKE_TOKEN not in problem + json.dumps(events)


def test_the_owner_can_link_from_a_terminal(tmp_path, monkeypatch):
    """No browser on the machine: the run prints the one-time link and waits for Start."""
    from countersign.connections import Connections
    from countersign.runner import wait_for_telegram_link

    said: list[str] = []

    async def body(sb, bot, fake):
        conn = Connections(sb.rt.rules, sb.smtp_port, "demo")
        assert await wait_for_telegram_link(conn, 0.1, said.append) is False   # no token: nothing to link
        conn.bot = bot
        assert await wait_for_telegram_link(conn, 0.6, said.append) is False   # the bot hasn't answered yet: no link to show
        await bot.identify()
        assert await wait_for_telegram_link(conn, 0.6, said.append) is False   # link shown, nobody pressed Start

        async def owner_presses_start():
            await asyncio.sleep(0.3)
            await bot.handle(_message(OWNER, f"/start {bot.code}"))

        press = asyncio.create_task(owner_presses_start())
        linked = await wait_for_telegram_link(conn, 5, said.append)
        await press
        return linked, bot.chat_id

    (linked, chat), _, _ = _run(tmp_path, monkeypatch, body, link=False)
    assert linked is True and chat == OWNER
    text = "\n".join(said)
    assert "isn't set" in said[0] and "not connected" in said[1]
    assert text.count("https://t.me/countersign_test_bot?start=") == 2 and "nobody pressed Start" in text
    assert said[-1].startswith("  telegram: a chat is linked")


def test_if_telegram_refuses_the_layout_the_words_still_arrive_plain(tmp_path, monkeypatch):
    class Picky(FakeTelegram):
        def __call__(self, request):
            body = json.loads(request.content or b"{}")
            if request.url.path.endswith("/sendMessage") and body.get("parse_mode") == "HTML" and "Approval" in body.get("text", ""):
                self.calls.append(("sendMessage", body))
                return httpx.Response(400, json={"ok": False, "description": "Bad Request: can't parse entities"})
            return super().__call__(request)

    async def body(sb, bot, fake):
        return await bot.send("Approval needed: £100.00 to Hearth & Field Dairy", "Payment PAY-9001: £100.00 to the account on file, on Fri 04 Dec.",
                              [("Approve £100.00", "APPROVE PAY-9001 0123456789ab")])

    ok, events, fake = _run(tmp_path, monkeypatch, body, fake=Picky())
    first, second = fake.sent("sendMessage")[-2:]
    assert ok and first.get("parse_mode") == "HTML" and "parse_mode" not in second
    assert "<b>" not in second["text"] and "Hearth & Field Dairy" in second["text"] and second["reply_markup"] == first["reply_markup"]
    assert [e["data"]["ok"] for e in events if e["kind"] == "telegram.sent"] == [True]
