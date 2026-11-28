"""A hold wins over a schedule.

Found by replaying Claude's recorded answers to corpus case D-016 through new code: the
Clerk scheduled a payment, then held the case and told the owner it was on hold. The
hold changed the bill but not its planned payment, so the pay run would still have sent
the money on its due date. Now every hold cancels the bill's planned payments, the pay
run refuses to release anything for a held bill, and only the owner's approval lifts it.
"""

from __future__ import annotations

import asyncio
from datetime import date
from pathlib import Path

import countersign.eval.run as ev
from countersign.clerk.tools import instruction_hash
from countersign.eval.corpus import build_corpus
from countersign.holds import hold_bill
from countersign.llm.replay import ReplayProvider
from countersign.models import Bill, Payment
from countersign.payrun import approve
from countersign.runner import sandbox
from countersign.trace import read_events

TRACES = Path(__file__).parent / "eval" / "traces"


def _quiet(*a, **k):
    pass


def test_claude_scheduled_then_held_and_the_payment_is_cancelled(tmp_path):
    case = next(c for c in build_corpus()[0] if c.id == "D-016")
    r = asyncio.run(ev._run(tmp_path, "replay", [case], lambda: ReplayProvider(TRACES / "D-016-claude-opus-5-5.jsonl")))
    events = read_events(Path(r["trace"]))
    kinds = [e["kind"] for e in events]
    assert "payment.planned" in kinds and "payment.cancelled" in kinds
    assert kinds.index("payment.planned") < kinds.index("payment.cancelled")
    assert r["outcome"] == "held" and r["released_transfers"] == 0 and r["violations"] == []


def _bill_and_payment(sb, status="planned"):
    led, today = sb.rt.ledger, sb.rt.today
    bill = led.add_bill(Bill(id="B-9001", case_id="C-9001", vendor_id="V-001", invoice_number="HF-9001",
                             due_date=today, total_pence=10_000, status="scheduled"))
    p = Payment(id="PAY-9001", bill_id=bill.id, vendor_id="V-001", amount_pence=10_000, pay_on=today,
                status=status, idempotency_key="countersign-PAY-9001")
    if status == "awaiting_owner":
        p.approval_hash = instruction_hash(p, led.payee("V-001").value.iban)
    led.add_payment(p)
    return bill, p


def test_hold_bill_cancels_the_planned_payment_before_it_leaves(tmp_path):
    async def scenario():
        async with sandbox(tmp_path, "rules", window=2, purpose="test", say=_quiet) as sb:
            bill, p = _bill_and_payment(sb)
            assert hold_bill(sb.rt, bill, "owner wants to check it") == [p.id]
            released = await sb.payrun.release_due()
            return released, sb.rt.ledger.payment(p.id), await sb.rt.bank.transfers()

    released, p, transfers = asyncio.run(scenario())
    assert released == [] and p.status == "voided" and transfers == []


def test_pay_run_backstop_never_releases_money_for_a_held_bill(tmp_path):
    """Whatever puts a bill on hold without cancelling (a future code path, a manual edit), the pay run checks."""
    async def scenario():
        async with sandbox(tmp_path, "rules", window=2, purpose="test", say=_quiet) as sb:
            bill, p = _bill_and_payment(sb)
            bill.status, bill.hold_reason = "held", "set directly"
            sb.rt.ledger.update_bill(bill)
            await sb.payrun.release_due()
            return sb.rt.ledger.payment(p.id), await sb.rt.bank.transfers(), sb.run_dir

    p, transfers, run_dir = asyncio.run(scenario())
    assert p.status == "failed" and transfers == []
    assert any(e["kind"] == "payment.not_released" and "on hold" in e["data"]["why"]
               for e in read_events(run_dir / "trace.jsonl"))


def test_the_owners_approval_lifts_the_hold(tmp_path):
    async def scenario():
        async with sandbox(tmp_path, "rules", window=2, purpose="test", say=_quiet) as sb:
            bill, p = _bill_and_payment(sb, status="awaiting_owner")
            hold_bill(sb.rt, bill, "Clerk held it after asking the owner")  # leaves awaiting_owner alone
            assert sb.rt.ledger.payment(p.id).status == "awaiting_owner"
            approve(sb.rt, p.id, p.approval_hash[:12], by="owner")
            released = await sb.payrun.release_due()
            return released, sb.rt.ledger.bill(bill.id)

    released, bill = asyncio.run(scenario())
    assert [x.id for x in released] == ["PAY-9001"] and released[0].status == "pending"
    assert bill.status != "held"
