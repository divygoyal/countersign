"""Putting a bill on hold. A hold wins over a schedule.

Found by replaying Claude's answers from the attack corpus: the Clerk scheduled a
payment, then held the case and told the owner "it is on hold for you to decide".
The hold changed the bill but not its planned payment, so the pay run would still
have sent the money on its due date. Every hold now cancels the bill's planned
payments before they leave. (Payments waiting for the owner are left alone: they
can't move without the owner anyway.)
"""

from __future__ import annotations

from .models import Bill
from .runtime import Runtime


def hold_bill(rt: Runtime, bill: Bill, why: str) -> list[str]:
    """Hold the bill and cancel its planned payments. Returns the ids cancelled."""
    bill.status, bill.hold_reason = "held", why
    rt.ledger.update_bill(bill)
    cancelled = []
    for p in rt.ledger.payments("planned"):
        if p.bill_id == bill.id:
            p.status = "voided"  # cancelled before it reached the bank, as the kill switch records it
            rt.ledger.update_payment(p)
            rt.trace.emit("payment.cancelled", case_id=bill.case_id, payment_id=p.id, bill_id=bill.id,
                          amount_pence=p.amount_pence, why=why)
            cancelled.append(p.id)
    return cancelled
