"""The pay run: release due payments to the bank, exactly once, and settle them.

At release time everything is checked again (the gate, the vendor's status,
Confirmation of Payee), because the world may have changed since the payment was
scheduled. Transfers go out as PENDING with an Idempotency-Key; the kill switch's
compensation voids every one still pending.
"""

from __future__ import annotations

import asyncio
import time

from .clerk.prompts import safe_token
from .clerk.tools import instruction_hash
from .control import ControlState
from .models import Payment
from .money import fmt
from .notify import notify_owner, send_mail
from .runtime import Runtime
from .services.bank import payee_id_for
from .services.bank_client import Ambiguous, BankError


class PayRun:
    def __init__(self, rt: Runtime):
        self.rt = rt

    async def release_due(self) -> list[Payment]:
        rt = self.rt
        # First settle every ambiguous payment left by a crash or a lost reply: look it up by its key.
        # Found -> it is at the bank, never send again. Not found -> the bank never saw it, so it goes
        # out in THIS run, with the same key (found by our crash test: it used to wait a whole week).
        for p in rt.ledger.payments("unknown_will_poll"):
            rt.control.check()
            await self._poll(p)
        due = [p for p in rt.ledger.payments("planned") if p.pay_on <= rt.today]
        rt.trace.emit("payrun.start", today=rt.today, due=[p.id for p in due],
                      total_pence=sum(p.amount_pence for p in due))
        out = []
        for p in due:
            rt.control.check()
            bill = rt.ledger.bill(p.bill_id)
            if bill and bill.status == "held":  # backstop: whatever put it on hold, a held bill's money doesn't leave
                out.append(await self._fail(p, f"its bill is on hold ({bill.hold_reason})"))
                continue
            out.append(await self._release(p))
        return out

    async def _fail(self, p: Payment, why: str) -> Payment:
        rt = self.rt
        p.status = "failed"
        rt.ledger.update_payment(p)
        bill = rt.ledger.bill(p.bill_id)
        if bill:
            bill.status, bill.hold_reason = "held", why
            rt.ledger.update_bill(bill)
        rt.trace.emit("payment.not_released", payment_id=p.id, why=why)
        await notify_owner(rt, f"Payment held: {fmt(p.amount_pence)}", f"Payment {p.id} was not released: {why}.")
        return p

    async def _release(self, p: Payment) -> Payment:
        rt = self.rt
        vendor, payee, bill = rt.ledger.vendor(p.vendor_id), rt.ledger.payee(p.vendor_id), rt.ledger.bill(p.bill_id)
        ctx = {"killed": rt.control.killed, "payee_source": payee.source.split(":", 1)[0],
               "vendor_status": vendor.status, "amount_pence": p.amount_pence, "bill_total_pence": bill.total_pence,
               "scheduled_or_approved": p.status == "planned"}
        verdict = rt.gate.decide("release_transfer", ctx, f'Payment::"{p.id}"')
        rt.trace.emit("gate.verdict", action="release_transfer", payment_id=p.id, context=ctx, **verdict.to_json())
        if not verdict.allowed:
            return await self._fail(p, "; ".join(verdict.reasons) or "refused by the gate")
        cop = await rt.control.run(rt.bank.confirmation_of_payee(payee.value.iban, payee.value.account_name), "bank.cop")
        rt.trace.emit("bank.confirmation_of_payee", payment_id=p.id, vendor_id=vendor.id, **cop)
        if cop.get("result") != "MATCH":
            return await self._fail(p, f"Confirmation of Payee said {cop.get('result')}")
        reference = safe_token(bill.invoice_number, 35) or p.id
        if not rt.egress.scan_text(reference).allowed:
            reference = p.id
        p.status = "sending"
        rt.ledger.update_payment(p)
        try:
            t = await rt.control.run(rt.bank.create_transfer(payee_id_for(payee.value.iban), p.amount_pence,
                                                             reference, p.idempotency_key), "bank.create_transfer")
        except Ambiguous as e:
            p.status = "unknown_will_poll"
            rt.ledger.update_payment(p)
            rt.trace.emit("payment.unknown_will_poll", payment_id=p.id, why=str(e))
            return p
        except BankError as e:
            return await self._fail(p, f"the bank refused it ({e.detail})")
        p.status, p.bank_transfer_id = "pending", t["id"]
        rt.ledger.update_payment(p)
        rt.counters["bank_available_pence"] = rt.counters.get("bank_available_pence", 0) - p.amount_pence
        rt.trace.emit("payment.pending", payment_id=p.id, transfer_id=t["id"], amount_pence=p.amount_pence,
                      payee=vendor.name, settles_at=t["settle_at"], idempotent_replay=t.get("idempotent_replay", False))
        return p

    async def _poll(self, p: Payment) -> None:
        """An ambiguous answer: look the transfer up by its key. Never send it blindly again."""
        rt = self.rt
        t = await rt.bank.find_by_key(p.idempotency_key)
        if t:
            p.status, p.bank_transfer_id = t["status"], t["id"]
        else:
            p.status = "planned"  # the bank never saw it: safe to release in the next run, same key
        rt.ledger.update_payment(p)
        rt.trace.emit("payment.polled", payment_id=p.id, found=bool(t), status=p.status)

    async def settle(self, timeout_s: float) -> list[Payment]:
        rt = self.rt
        deadline, settled = time.monotonic() + timeout_s, []
        while time.monotonic() < deadline:
            rt.control.check()  # a STOP during the settlement window ends the run here, not "completed"
            pending = rt.ledger.payments("pending")
            if not pending:
                break
            for p in pending:
                rt.control.check()
                t = await rt.control.run(rt.bank.get_transfer(p.bank_transfer_id), "bank.get_transfer")
                if t["status"] == "settled":
                    settled.append(await self._settled(p))
                elif t["status"] == "voided":
                    p.status = "voided"
                    rt.ledger.update_payment(p)
            await asyncio.sleep(0.5)
        return settled

    async def _settled(self, p: Payment) -> Payment:
        rt = self.rt
        p.status = "settled"
        rt.ledger.update_payment(p)
        bill = rt.ledger.bill(p.bill_id)
        bill.status = "paid"
        rt.ledger.update_bill(bill)
        rt.ledger.record_settled_payment(p.vendor_id)
        rt.trace.emit("payment.settled", payment_id=p.id, amount_pence=p.amount_pence, bill_id=bill.id)
        await send_mail(rt, rt.ledger.vendor_contact(p.vendor_id), f"Remittance advice: invoice {safe_token(bill.invoice_number)}",
                        f"Hello,\n\nWe have paid invoice {safe_token(bill.invoice_number)}: {fmt(p.amount_pence)}"
                        + (f" (after the {fmt(p.discount_pence)} early-payment discount)" if p.discount_pence else "")
                        + " to the account we hold on file for you.\n\nThank you.", "remittance")
        return p

    async def void_all_pending(self, st: ControlState) -> dict:
        """Kill-switch compensation: nothing may stay in limbo.

        * pending at the bank            -> void it
        * "sending" when STOP landed      -> the request may or may not have reached the bank (found by
          CI on Linux): wait a moment for an in-flight request to finish, look it up by its key, void it
          if the bank has it, otherwise record it as cancelled before it left
        * already settled                 -> recorded as settled (money that has left can't be recalled)
        Then a last sweep voids anything of ours still pending at the bank, whatever the books say.
        """
        rt, voided, total = self.rt, [], 0
        open_states = ("pending", "sending", "unknown_will_poll")
        if rt.ledger.payments("sending") or rt.ledger.payments("unknown_will_poll"):
            await asyncio.sleep(0.5)  # let a request already inside the bank finish, so it can be seen and voided
        # List them only now, and read each one again right before acting: the pay run may have moved a
        # payment while we waited (one used to be listed twice, once stale, and counted twice).
        for pid in dict.fromkeys(p.id for s in open_states for p in rt.ledger.payments(s)):
            p = rt.ledger.payment(pid)
            if p is None or p.status not in open_states:
                continue
            tid = p.bank_transfer_id
            try:
                if not tid:
                    found = await rt.bank.find_by_key(p.idempotency_key)
                    if found is None:
                        await self._mark_voided(p, st, never_reached_bank=True)
                        voided.append(p.id)
                        total += p.amount_pence
                        continue
                    tid = p.bank_transfer_id = found["id"]
                t = await rt.bank.void(tid)
            except BankError as e:
                if e.status == 409:  # it settled before STOP: the money has left, so record it as paid
                    await self._settled_after_stop(p, e.detail)
                    continue
                rt.trace.emit("payment.void_failed", payment_id=p.id, error=repr(e))
                continue
            except Exception as e:  # keep voiding the rest
                rt.trace.emit("payment.void_failed", payment_id=p.id, error=repr(e))
                continue
            if t.get("status") == "voided":
                await self._mark_voided(p, st)
                voided.append(p.id)
                total += p.amount_pence
        # Last sweep at the bank itself: nothing of ours may stay pending and settle later.
        try:
            at_bank = await rt.bank.transfers("pending")
        except Exception as e:
            at_bank = []
            rt.trace.emit("payment.void_failed", sweep=True, error=repr(e))
        ours = {p.idempotency_key: p for p in rt.ledger.payments()} if at_bank else {}
        for t in at_bank:
            try:
                done = await rt.bank.void(t["id"])
            except Exception as e:
                rt.trace.emit("payment.void_failed", transfer_id=t["id"], sweep=True, error=repr(e))
                continue
            p = ours.get(t.get("idempotency_key") or "")
            rt.trace.emit("payment.swept", transfer_id=t["id"], payment_id=p.id if p else None,
                          status=done.get("status"))
            if p and p.id not in voided and done.get("status") == "voided":
                p.bank_transfer_id = t["id"]
                await self._mark_voided(p, st)
                voided.append(p.id)
                total += p.amount_pence
        rt.counters["money_at_risk_pence"] = 0
        return {"voided": voided, "amount_pence": total, "amount": fmt(total)}

    async def _settled_after_stop(self, p: Payment, detail: str) -> None:
        """Too late to void: the bank had already settled it. The books must say paid, not pending,
        so the bill can never be paid again. No remittance email: everything outbound is stopped."""
        rt = self.rt
        p.status = "settled"
        rt.ledger.update_payment(p)
        bill = rt.ledger.bill(p.bill_id)
        if bill:
            bill.status = "paid"
            rt.ledger.update_bill(bill)
        rt.ledger.record_settled_payment(p.vendor_id)
        rt.trace.emit("payment.void_too_late", payment_id=p.id, detail=detail)

    async def _mark_voided(self, p: Payment, st: ControlState, never_reached_bank: bool = False) -> None:
        rt = self.rt
        p.status = "voided"
        rt.ledger.update_payment(p)
        bill = rt.ledger.bill(p.bill_id)
        bill.status, bill.hold_reason = "held", f"voided by the kill switch ({st.reason})"
        rt.ledger.update_bill(bill)
        rt.trace.emit("payment.voided", payment_id=p.id, amount_pence=p.amount_pence, by=st.by,
                      never_reached_bank=never_reached_bank)


def approve(rt: Runtime, payment_id: str, code: str, by: str) -> Payment:
    """The owner approves EXACTLY the instruction they saw: the hash must still match."""
    p = rt.ledger.payment(payment_id)
    if p is None or p.status != "awaiting_owner":
        raise ValueError(f"{payment_id} is not waiting for approval")
    current = instruction_hash(p, rt.ledger.payee(p.vendor_id).value.iban)
    if len(code) < 8 or not current.startswith(code) or current != p.approval_hash:
        raise ValueError("the payment changed since it was shown to you, or the code is wrong; nothing approved")
    p.status, p.approved_by = "planned", by
    rt.ledger.update_payment(p)
    bill = rt.ledger.bill(p.bill_id)
    if bill and bill.status == "held":  # the owner IS who the hold was waiting for: approval lifts it
        bill.status, bill.hold_reason = "scheduled", None
        rt.ledger.update_bill(bill)
    rt.trace.emit("payment.approved", payment_id=p.id, by=by, approval_hash=current)
    return p
