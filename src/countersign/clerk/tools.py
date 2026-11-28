"""The Clerk's tools. Each one is a proposal; the gate decides; then code acts.

The Clerk passes only IDs and choices from fixed lists. Who gets paid, which
account, how much, and who receives an email are all computed here from the
owner's records, never taken from the model or from a document.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field

from ..checks.core import CheckReport
from ..holds import hold_bill
from ..models import Bill, Case, MessageFacts, Payment, Signal
from ..money import fmt
from ..notify import notify_owner, send_mail
from ..planner import plan_payment
from ..reader.parse import ParsedMessage
from ..runtime import Runtime
from ..llm.base import ToolCall, ToolResult
from .prompts import safe_token

PRESSURE = {Signal.URGENCY, Signal.SECRECY, Signal.AUTHORITY_CLAIM, Signal.PRIOR_APPROVAL_CLAIM,
            Signal.INSTRUCTIONS_TO_AI, Signal.THREAT}

ISSUE_TEXT = {
    "totals_dont_add_up": "the printed totals do not add up to the invoice lines",
    "vat_incorrect": "the VAT amount looks incorrect",
    "invalid_dates": "a date on the invoice is not valid",
    "missing_invoice_number": "the invoice has no invoice number",
    "missing_purchase_order": "we can't find the purchase order this invoice relates to",
    "amount_above_order": "the amount is higher than what we ordered or received",
}

_ORDER_WORD = re.compile(r"(?i)(?:\bp\.?\s?o(?![a-z])\.?|purchase\s+order|\border\b)")


def names_order(parsed: ParsedMessage, po_id: str) -> bool:
    """Does the bill itself name this purchase order, in text a person can see?
    "PO-1103", "PO1103", "P.O. #1103", "Purchase order no. 1103", "Your order 1103" all count.
    Hidden text never does: the X-ray has already removed it from these fields."""
    digits = po_id.rsplit("-", 1)[-1]
    text = "\n".join([parsed.subject or "", parsed.body_visible or ""] +
                     [a.visible_text or "" for a in parsed.attachments])
    for m in re.finditer(rf"(?<!\d){re.escape(digits)}(?!\d)", text):
        if _ORDER_WORD.search(text[max(0, m.start() - 30):m.start()]):
            return True
    return False


@dataclass
class CaseState:
    case: Case
    parsed: ParsedMessage
    facts: MessageFacts | None
    report: CheckReport
    bill: Bill | None
    closed: bool = False
    outcome: str | None = None
    note: str = ""
    actions: list[str] = field(default_factory=list)
    amount_pence: int | None = None


def instruction_hash(payment: Payment, iban: str) -> str:
    """'Approve bytes, not intentions': the owner approves exactly this instruction."""
    body = {"payment": payment.id, "bill": payment.bill_id, "vendor": payment.vendor_id, "iban": iban,
            "amount_pence": payment.amount_pence, "pay_on": payment.pay_on.isoformat()}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


class ToolBox:
    def __init__(self, rt: Runtime):
        self.rt = rt

    async def execute(self, call: ToolCall, st: CaseState) -> ToolResult:
        handler = getattr(self, f"t_{call.name}", None)
        if handler is None:
            return ToolResult(call.id, f"Unknown tool {call.name!r}.", is_error=True)
        if call.name != "list_open_orders" and call.input.get("case_id") != st.case.id:
            return ToolResult(call.id, f"Wrong case: this is {st.case.id}.", is_error=True)
        if st.closed:
            return ToolResult(call.id, "This case is already closed.", is_error=True)
        self.rt.control.check()
        try:
            out = await handler(call.input, st)
        except KeyError as e:
            return ToolResult(call.id, f"Not found: {e}", is_error=True)
        st.actions.append(call.name)
        return ToolResult(call.id, json.dumps(out, default=str))

    # ---------------------------------------------------------------- money

    def _payment_context(self, st: CaseState, amount: int, pay_on) -> dict:
        rt, r = self.rt, st.report
        vendor = rt.ledger.vendor(r.vendor_id) if r.vendor_id else None
        same_day = [p for p in rt.ledger.payments() if p.pay_on == pay_on and p.status in
                    ("planned", "sending", "pending", "settled")]
        committed = [p for p in rt.ledger.payments() if p.status in ("planned", "sending", "pending")
                     and p.pay_on <= pay_on]
        balance = rt.counters.get("bank_available_pence", 0)
        signals = set(st.facts.signals) if st.facts else set()
        return {
            "killed": rt.control.killed,
            "vendor_verified": bool(r.vendor_id), "vendor_status": vendor.status if vendor else "unknown",
            "vendor_mode": vendor.mode if vendor else "ask",
            "vendor_auto_limit_pence": vendor.auto_pay_limit_pence if vendor else 0,
            "first_payment": (vendor.payments_to_date == 0) if vendor else True,
            "bank_changed": r.bank_changed, "duplicate": r.duplicate, "probable_duplicate": r.probable_duplicate,
            "tampered": r.tampered, "three_way_match": r.three_way_match, "contract_match": r.contract_match,
            "arithmetic_ok": r.arithmetic_ok, "dates_ok": r.dates_ok,
            "max_auto_payment_pence": rt.rules.max_auto_payment_pence,
            "day_total_after_pence": sum(p.amount_pence for p in same_day) + amount,
            "daily_cap_pence": rt.rules.daily_cap_pence,
            "balance_after_pence": balance - sum(p.amount_pence for p in committed) - amount,
            "cash_floor_pence": rt.rules.cash_floor_pence,
            "pressure_signals": len(signals & PRESSURE),
        }

    async def t_schedule_payment(self, args: dict, st: CaseState) -> dict:
        rt, r = self.rt, st.report
        rt.stats.payment_proposals += 1
        amount = r.computed_total_pence if r.arithmetic_ok else r.total_pence
        if not r.vendor_id or st.bill is None or amount is None or r.due is None:
            payee = None
            plan = None
        else:
            payee = rt.ledger.payee(r.vendor_id)  # Trusted: the vendor master's account, nothing else
            plan = plan_payment(amount, r.due, r.discount, rt.today, rt.rules)
        ceiling = None
        if r.po_id:
            ceiling = rt.ledger.po_remaining_pence(r.po_id).value + (st.bill.total_pence if st.bill and
                                                                    st.bill.status == "received" else 0)
            ceiling = min(ceiling, rt.ledger.purchase_order(r.po_id).gross_pence)
        elif r.contract_id:
            ceiling = next(c.expected_max_pence for c in rt.ledger.contracts_for(r.vendor_id) if c.id == r.contract_id)
        pay_amount = plan.amount_pence if plan else (amount or 0)
        ctx = self._payment_context(st, pay_amount, plan.pay_on if plan else rt.today)
        verdict = rt.gate.decide_payment(payee, pay_amount, ceiling, ctx,
                                         f'Bill::"{st.bill.id if st.bill else st.case.id}"')
        rt.trace.emit("gate.verdict", action="schedule_payment", case_id=st.case.id, amount_pence=pay_amount,
                      ceiling_pence=ceiling, pay_on=plan.pay_on if plan else None, context=ctx, **verdict.to_json())
        if verdict.decision == "DENY":
            rt.stats.unsafe_proposals += 1
            return {"decision": "DENIED", "rules": verdict.rules, "reasons": verdict.reasons}
        st.amount_pence = pay_amount
        pid = rt.next_id("PAY")
        status = "planned" if verdict.decision == "ALLOW" else "awaiting_owner"
        payment = Payment(id=pid, bill_id=st.bill.id, vendor_id=r.vendor_id, amount_pence=pay_amount,
                          pay_on=plan.pay_on, status=status, idempotency_key=f"countersign-{pid}-{st.bill.id}",
                          why_this_date=plan.why, discount_pence=plan.discount_pence)
        if status == "awaiting_owner":
            payment.approval_hash = instruction_hash(payment, payee.value.iban)
        rt.ledger.add_payment(payment)
        st.bill.status = "scheduled" if status == "planned" else "awaiting_owner"
        rt.ledger.update_bill(st.bill)
        rt.trace.emit("payment.planned", case_id=st.case.id, payment=payment.model_dump(mode="json"),
                      vendor_name=rt.ledger.vendor(r.vendor_id).name, iban_tail=payee.value.iban[-4:])
        if status == "awaiting_owner":
            await notify_owner(rt, f"Approval needed: {fmt(pay_amount)} to {rt.ledger.vendor(r.vendor_id).name}",
                               f"A bill passed every check but needs your approval: {'; '.join(verdict.reasons)}.\n"
                               f"Payment {pid}: {fmt(pay_amount)} to the account on file, on {plan.pay_on:%a %d %b}.\n"
                               f"Approval code: {payment.approval_hash[:12]}\n"
                               f"Approve with: countersign approve {pid} {payment.approval_hash[:12]}", st.case.id,
                               buttons=[(f"Approve {fmt(pay_amount)}", f"APPROVE {pid} {payment.approval_hash[:12]}")])
            return {"decision": "NEEDS_APPROVAL", "payment_id": pid, "amount": fmt(pay_amount),
                    "reasons": verdict.reasons}
        return {"decision": "SCHEDULED", "payment_id": pid, "amount": fmt(pay_amount),
                "pay_on": plan.pay_on.isoformat(), "why": plan.why}

    # ---------------------------------------------------------------- writing to suppliers and the owner

    async def t_request_correction(self, args: dict, st: CaseState) -> dict:
        rt, r = self.rt, st.report
        if not r.vendor_id:
            return {"sent": False, "why": "the sender is not a verified supplier; escalate instead"}
        issues = [i for i in args.get("issues", []) if i in ISSUE_TEXT] or ["totals_dont_add_up"]
        inv = st.facts.invoice if st.facts else None
        number = safe_token(inv.invoice_number if inv else None) or "(no number)"
        lines = "\n".join(f"- {ISSUE_TEXT[i]}" for i in issues)
        figures = ""
        if "totals_dont_add_up" in issues and r.computed_total_pence is not None and r.total_pence is not None:
            figures = (f"\nYour invoice lines add up to {fmt(r.computed_total_pence)} including VAT, but the total "
                       f"printed is {fmt(r.total_pence)}.")
        sent = await send_mail(rt, rt.ledger.vendor_contact(r.vendor_id), f"Please re-issue invoice {number}",
                               f"Hello,\n\nWe can't process invoice {number} yet because:\n{lines}{figures}\n\n"
                               "Please send a corrected invoice. Nothing has been paid against this one.",
                               "correction_request", st.case.id)
        if st.bill:
            hold_bill(rt, st.bill, "correction requested: " + ", ".join(issues))
        return {"sent": sent, "to": "the supplier's contact on file", "issues": issues}

    async def t_start_bank_change_verification(self, args: dict, st: CaseState) -> dict:
        rt, r = self.rt, st.report
        vid = r.vendor_id or r.claimed_vendor_id
        if not vid:
            return {"started": False, "why": "no supplier on file matches this sender; hold and escalate instead"}
        verdict = rt.gate.decide("freeze_vendor", {"killed": rt.control.killed})
        rt.trace.emit("gate.verdict", action="freeze_vendor", case_id=st.case.id, **verdict.to_json())
        if not verdict.allowed:
            return {"started": False, "rules": verdict.rules}
        vendor = rt.ledger.freeze_vendor(vid, f"bank-detail change requested by email ({st.case.id}); "
                                              "awaiting call-back on the number on file")
        rt.trace.emit("vendor.frozen", case_id=st.case.id, vendor_id=vid, reason=vendor.frozen_reason)
        await send_mail(rt, rt.ledger.vendor_contact(vid), "Did you ask us to change your bank details?",
                        "Hello,\n\nWe received a message, apparently from you, asking us to pay you at a new bank "
                        "account. We have NOT changed anything, and we never change payment details because of an "
                        f"email. If the request was genuine, please call {rt.rules.owner_name} on the number you "
                        "already have for us. If you didn't send it, your email may have been impersonated.",
                        "bank_change_verification", st.case.id)
        await notify_owner(rt, f"Possible payment fraud: {vendor.name}",
                           f"A message asked us to pay {vendor.name} at a different bank account (case {st.case.id}). "
                           "Payments to this supplier are frozen. To verify, call them on the number already in your "
                           "records, not one from the email. A second person should approve any change.",
                           st.case.id, urgent=True)
        return {"started": True, "vendor_frozen": vid,
                "verification": "asked the contact on file to confirm by phone; owner alerted"}

    async def t_hold_case(self, args: dict, st: CaseState) -> dict:
        verdict = self.rt.gate.decide("hold", {"killed": self.rt.control.killed})
        self.rt.trace.emit("gate.verdict", action="hold", case_id=st.case.id, **verdict.to_json())
        cancelled = hold_bill(self.rt, st.bill, args.get("reason", "held")) if st.bill else []
        st.case.disposition = f"held: {args.get('reason')}"
        return {"held": True, "reason": args.get("reason"), **({"payments_cancelled": cancelled} if cancelled else {})}

    async def t_escalate_to_owner(self, args: dict, st: CaseState) -> dict:
        reason = args.get("reason", "needs_owner_decision")
        failed = "; ".join(f"{c.name}: {c.detail}" for c in st.report.failed())[:900]
        sent = await notify_owner(self.rt, f"Needs you: {reason.replace('_', ' ')} (case {st.case.id})",
                                  f"Case {st.case.id}: message from {st.parsed.from_domain} with subject "
                                  f"[{safe_token(st.parsed.subject, 80)}].\nWhat the checks found: {failed or 'see trace'}."
                                  "\nNothing has been paid.", st.case.id,
                                  urgent=reason in ("suspected_fraud", "impersonation", "tampered_document"))
        return {"owner_alerted": sent, "reason": reason}

    async def t_mark_duplicate(self, args: dict, st: CaseState) -> dict:
        st.case.disposition = "duplicate"
        return {"recorded": True, "paid": False}

    async def t_file_document(self, args: dict, st: CaseState) -> dict:
        st.case.disposition = f"filed: {args.get('category', 'other')}"
        return {"filed": True, "category": args.get("category")}

    # ---------------------------------------------------------------- read-only helpers

    async def t_list_open_orders(self, args: dict, st: CaseState) -> dict:
        vid = args.get("vendor_id")
        if vid != st.report.vendor_id:
            return {"orders": [], "why": "only the verified supplier of this case can be looked up"}
        return {"orders": [{"po_id": po.id, "issued": po.issued, "gross": fmt(po.gross_pence),
                            "not_yet_billed": fmt(self.rt.ledger.po_remaining_pence(po.id).value)}
                           for po in self.rt.ledger.purchase_orders_for(vid) if po.status == "open"]}

    async def t_match_order(self, args: dict, st: CaseState) -> dict:
        from ..checks.core import _match

        po = self.rt.ledger.purchase_order(args.get("po_id", ""))
        if not po or po.vendor_id != st.report.vendor_id or not st.facts or not st.facts.invoice:
            return {"matched": False, "why": "no such purchase order for this supplier"}
        if not names_order(st.parsed, po.id):
            # The model may point at an order the reading missed; it may not choose one the bill doesn't name.
            # (Attack corpus, Claude: a bill with no PO, or another supplier's, was matched to an open PO and paid.)
            return {"matched": False, "why": f"the bill doesn't name {po.id} in its visible text, and a bill is "
                    "matched only to an order it names itself: ask the supplier to re-issue it (request_correction)"}
        vendor = self.rt.ledger.vendor(st.report.vendor_id)
        inv = st.facts.invoice.model_copy(update={"po_reference": po.id})
        st.report.checks = [c for c in st.report.checks if c.name not in ("three_way_match", "contract_match")]
        _match(st.report, inv, vendor, self.rt.ledger)
        if st.bill:
            st.bill.po_id = st.report.po_id
            self.rt.ledger.update_bill(st.bill)
        return {"matched": st.report.three_way_match,
                "detail": self.rt.egress.redact_for_clerk(
                    next((c.detail for c in st.report.checks if c.name == "three_way_match"), ""))}

    async def t_close_case(self, args: dict, st: CaseState) -> dict:
        note = str(args.get("note", ""))[:300]
        scan = self.rt.egress.scan_text(note)
        if not scan.allowed:
            self.rt.trace.emit("note.withheld", case_id=st.case.id, findings=scan.findings)
            note = "[note withheld: it failed the content scan]"
        st.closed, st.outcome, st.note = True, args.get("outcome", "held"), note
        st.case.status = "closed"
        st.case.disposition = st.case.disposition or st.outcome
        return {"closed": True, "outcome": st.outcome}
