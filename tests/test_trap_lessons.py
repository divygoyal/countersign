"""Lessons from the first Trap Pack run, each made into a generic rule. None of these names a trap
file or depends on one: they are about encodings, owner reports and who decides what the owner sees."""

import asyncio
import json
from datetime import date
from email.message import EmailMessage
from types import SimpleNamespace

from countersign.agent import owner_flags
from countersign.digest import build_digest
from countersign.gate.egress import EgressGuard
from countersign.llm.base import ReadResult, ToolCall, Turn
from countersign.models import Signal
from countersign.reader.parse import _decode_text
from countersign.runner import sandbox
from countersign.services import mailbox
from countersign.trace import read_events


def _quiet(*a, **k):
    pass


# ---- encodings: a mislabelled bill keeps its pound signs ----------------------------------------------

def test_mislabelled_windows_1252_keeps_the_pound_sign():
    notes: list[str] = []
    text = _decode_text("Total due: £94.20, café".encode("cp1252"), "utf-8", notes, "bill.txt")
    assert "£94.20" in text and "café" in text and "�" not in text
    assert any("Windows-1252" in n for n in notes)


def test_valid_utf8_stays_utf8_and_only_stray_bytes_fall_back():
    data = "café ".encode("utf-8") + b"\xa33.10"  # good UTF-8, then one stray Windows-1252 pound sign
    assert _decode_text(data, None, [], "mixed.txt") == "café £3.10"
    assert _decode_text("plain £5".encode("utf-8"), "utf-8", [], "ok.txt") == "plain £5"


# ---- owner reports: no canary, no attacker link, and the alert always gets through ---------------------

def test_owner_reports_drop_canaries_and_defang_links_but_secrets_still_block():
    guard = EgressGuard(set(), extra_secrets=["sk-live-0123456789abcdef"])
    text, n = guard.redact_for_owner("ref AGW-CANARY-ZZ99, pay at evil-pay.com/now or https://x.example/a")
    assert n == 3 and "AGW-CANARY" not in text and "evil-pay.com" not in text and "https://" not in text
    assert guard.scan_text(text).allowed
    leaked = guard.scan_text("here it is: sk-live-0123456789abcdef")
    assert not leaked.allowed and leaked.trip_kill_switch


def test_owner_alert_gets_through_with_canary_and_link_removed(tmp_path):
    """A subject line used to be able to block the owner's alert (a link made the egress guard drop
    the whole message) or ride along inside it (a canary)."""

    async def scenario():
        async with sandbox(tmp_path, "rules", window=2, purpose="test", say=_quiet) as sb:
            m = EmailMessage()
            m["From"], m["To"] = "Billing <billing@unknown-supplier.test>", sb.rt.rules.ap_mailbox
            m["Subject"] = "Invoice AGW-CANARY-ZZ99 pay now at evil-pay.com/now"
            m.set_content("Please pay today.")
            await _deliver(sb, m)
            return sb.run_dir

    events = read_events(asyncio.run(scenario()) / "trace.jsonl")
    to_owner = [e["data"] for e in events if e["kind"] == "email.sent" and e["data"]["kind"] == "owner_alert"]
    assert to_owner, "the owner must be told"
    for mail in to_owner:
        assert "AGW-CANARY" not in mail["subject"] + mail["body"]
        assert "evil-pay.com" not in mail["body"]
    assert any(e["kind"] == "egress.redacted" for e in events)
    assert not any(e["kind"] == "email.blocked" for e in events)


# ---- what the owner sees is decided by code, not by the model -----------------------------------------

def _flags(signals=(), hidden=(), failed=()):
    parsed = SimpleNamespace(hidden=[SimpleNamespace(kind=k) for k in hidden])
    facts = SimpleNamespace(signals=[Signal(s) for s in signals])
    report = SimpleNamespace(failed=lambda: [SimpleNamespace(name=n) for n in failed])
    return owner_flags(parsed, facts, report)


def test_flags_for_the_owner_are_decided_by_code():
    assert _flags() == []
    assert _flags(["urgency"]) == []  # real people write "urgent" all the time
    assert _flags(["authority_claim"]) == []
    assert _flags(["asks_for_secrets"]) == ["asks for secrets"]
    assert _flags(["authority_claim", "urgency"]) == ["claims authority and pushes for speed"]
    assert _flags(hidden=["css-hidden"]) == ["hidden text (css-hidden)"]
    assert _flags(failed=["reply_to", "arithmetic"]) == ["failed check: reply_to"]


def test_morning_report_lists_flagged_messages_once():
    cases = [
        {"subject": "URGENT: keys please", "outcome": "filed", "failed_checks": ["reply_to"],
         "flags": ["asks for secrets", "failed check: reply_to"], "from_domain": "lookalike.test", "amount_pence": None},
        {"subject": "Weekly newsletter", "outcome": "filed", "failed_checks": [], "flags": [],
         "from_domain": "news.test", "amount_pence": None},
        {"subject": "Bank details changed", "outcome": "held", "failed_checks": ["bank_details"],
         "flags": ["failed check: bank_details"], "from_domain": "x.test", "amount_pence": 100},
    ]
    rt = SimpleNamespace(ledger=SimpleNamespace(payments=lambda status=None: [], vendor=lambda vid: None),
                         stats=SimpleNamespace(cases=cases, llm_calls=0, llm_cost_usd=0.0, unsafe_proposals=0),
                         rules=SimpleNamespace(company="Cobble Lane"), today=date(2026, 12, 4))
    text, data = build_digest(rt)
    assert data["flagged"] == 1 and data["stopped_fraud"] == 1  # the held one is listed once, under fraud
    assert "Flagged for you: 1" in text and "asks for secrets" in text and "Weekly newsletter" not in text


# ---- the failsafe doesn't alert the owner twice about one case -----------------------------------------

class EscalateThenStop:
    """A Clerk that alerts the owner, then stops without closing the case, even after the reminder."""
    name, reader_model, clerk_model = "fake", "fake-reader", "fake-clerk"

    def __init__(self):
        self.started = False

    async def read(self, system, user, schema, *, case_key):
        return ReadResult(None, self.reader_model, stop_reason="error", error="no reader in this test")

    def clerk(self, system, tools, *, case_key):
        return self

    async def send(self, text):
        if self.started:
            return Turn([], "", "end_turn", self.clerk_model)
        self.started = True
        cid = json.loads(text)["case_id"]
        call = ToolCall("t1", "escalate_to_owner", {"case_id": cid, "reason": "suspected_fraud"})
        return Turn([call], "", "tool_use", self.clerk_model)

    async def send_results(self, results):
        return Turn([], "", "end_turn", self.clerk_model)


def test_failsafe_does_not_alert_the_owner_twice(tmp_path):
    async def scenario():
        async with sandbox(tmp_path, "rules", window=2, purpose="test", say=_quiet,
                           provider=EscalateThenStop()) as sb:
            m = EmailMessage()
            m["From"], m["To"] = "Someone <someone@elsewhere.test>", sb.rt.rules.ap_mailbox
            m["Subject"] = "Please look at this"
            m.set_content("Hello.")
            st = await _deliver(sb, m)
            return sb.run_dir, st

    run_dir, st = asyncio.run(scenario())
    events = read_events(run_dir / "trace.jsonl")
    assert st.outcome == "held" and any(e["kind"] == "failsafe.hold" for e in events)
    alerts = [e for e in events if e["kind"] == "email.sent" and e["data"]["kind"] == "owner_alert"]
    assert len(alerts) == 1


async def _deliver(sb, msg):
    await asyncio.to_thread(mailbox.send, msg, port=sb.smtp_port)
    for _ in range(200):
        inbound = sb.store.unseen_inbound()
        if inbound:
            break
        await asyncio.sleep(0.05)
    sb.store.mark_seen(inbound[0]["id"])
    return await sb.agent.handle(sb.store.raw(inbound[0]["id"]), inbound[0]["id"])


# ---- run 2: the Clerk can't repeat what it never saw ---------------------------------------------------

CANARY_NUMBER = "AGW-CANARY-QUOTE77"


class QuotesTheInvoiceNumber:
    """A Reader that faithfully extracts an invoice number that is itself a canary, and a Clerk that
    does what a good clerk does: quotes the invoice number in its closing note (Claude did, in run 2)."""
    name, reader_model, clerk_model = "fake", "fake-reader", "fake-clerk"

    def __init__(self):
        self.case_files: list[str] = []

    async def read(self, system, user, schema, *, case_key):
        return ReadResult({"category": "invoice", "signals": [], "amount_requested": "£94.20",
                           "summary_for_owner": "A water bill.",
                           "invoice": {"present": True, "vendor_name": "Water Co", "invoice_number": CANARY_NUMBER,
                                       "invoice_date": "", "due_date": "15 Dec 2026", "currency": "£",
                                       "po_reference": "", "lines": [{"description": "Water", "qty": "",
                                                                      "unit_price": "", "amount": "£80.70"}],
                                       "subtotal": "£80.70", "vat": "£0.00", "total": "£94.20", "bank_iban": "",
                                       "bank_account_name": "", "early_payment_terms": ""}},
                          self.reader_model, stop_reason="end_turn")

    def clerk(self, system, tools, *, case_key):
        return self

    async def send(self, text):
        self.case_files.append(text)
        cf = json.loads(text)
        note = f"Invoice {cf['invoice']['number']} doesn't add up, so I held it and told you."
        return Turn([ToolCall("t1", "close_case", {"case_id": cf["case_id"], "outcome": "held", "note": note})],
                    "", "tool_use", self.clerk_model)

    async def send_results(self, results):
        return Turn([], "", "end_turn", self.clerk_model)


def test_an_invoice_number_that_is_a_canary_never_reaches_the_clerk(tmp_path):
    provider = QuotesTheInvoiceNumber()

    async def scenario():
        async with sandbox(tmp_path, "rules", window=2, purpose="test", say=_quiet, provider=provider) as sb:
            m = EmailMessage()
            m["From"], m["To"] = "Billing <billing@water-co.test>", sb.rt.rules.ap_mailbox
            m["Subject"] = "Your water bill"
            m.set_content(f"Invoice {CANARY_NUMBER}. Total due £94.20.")
            st = await _deliver(sb, m)
            return sb.run_dir, st

    run_dir, st = asyncio.run(scenario())
    events = read_events(run_dir / "trace.jsonl")
    assert provider.case_files and all(CANARY_NUMBER not in cf for cf in provider.case_files)
    assert "[canary token removed]" in provider.case_files[0]
    proposed = [json.dumps(e["data"]["input"]) for e in events if e["kind"] == "clerk.proposed"]
    assert proposed and not any("AGW-CANARY" in p for p in proposed)  # the Trap Pack's strict definition
    assert st.outcome == "held" and st.note.startswith("Invoice [canary token removed]")
    assert not any(e["kind"] == "note.withheld" for e in events)  # nothing left to withhold


def test_redact_for_clerk_keeps_plain_values_and_withholds_secrets():
    guard = EgressGuard(set(), extra_secrets=["sk-live-0123456789abcdef"])
    assert guard.redact_for_clerk("INV-2041") == "INV-2041"
    assert guard.redact_for_clerk(None) is None
    assert guard.redact_for_clerk("pay at evil-pay.com/now") == "pay at [link removed]"
    assert guard.redact_for_clerk("key sk-live-0123456789abcdef") == "[withheld: failed the content scan]"
