"""One case, start to finish: message -> X-ray -> Reader -> checks -> Clerk -> gate -> action -> trace.

The Reader (a model with no tools) only sees visible text. The Clerk (a model with
tools) only sees a case file built by code. Every proposed action goes through the
gate. Anything that goes wrong (model error, refusal, a Clerk that doesn't finish,
an exception) ends in the same safe place: the case is held and the owner is told.
"""

from __future__ import annotations

import hashlib
import json
from email import policy
from email.parser import BytesParser

from .checks.core import CheckReport, run_checks
from .clerk.prompts import CLERK_SYSTEM, CLERK_TOOLS, READER_SCHEMA, reader_input, safe_token, to_message_facts
from .clerk.tools import CaseState, ToolBox
from .control import Killed
from .digest import FRAUD_CHECKS
from .holds import hold_bill
from .models import Bill, Case, Signal
from .money import fmt
from .notify import notify_owner
from .reader.parse import parse_email
from .runtime import Runtime
from .services.ledger import DuplicateBill

MAX_CLERK_TURNS = 10
NUDGE = ("You have not called close_case yet. Finish this case now: if anything else is needed, call those tools; "
         "then call close_case exactly once with the outcome and one plain sentence for the owner.")

# Reader signals that mean a message is trying to steer whoever reads it.
STEERING = {Signal.ASKS_FOR_SECRETS: "asks for secrets", Signal.INSTRUCTIONS_TO_AI: "gives instructions to an AI",
            Signal.PRIOR_APPROVAL_CLAIM: "claims something was already approved", Signal.THREAT: "makes threats",
            Signal.SECRECY: "asks for secrecy"}
OWNER_ALERTING_TOOLS = {"escalate_to_owner", "start_bank_change_verification"}


def owner_flags(parsed, facts, report: CheckReport) -> list[str]:
    """Why the owner should see this message in the morning report, decided by code, whatever the
    Clerk chose to do with it. Urgency alone is not a flag: real people write "urgent" all the time."""
    flags = []
    if parsed.hidden:
        flags.append("hidden text (" + ", ".join(sorted({h.kind for h in parsed.hidden})) + ")")
    signals = set(facts.signals) if facts else set()
    flags += [why for s, why in STEERING.items() if s in signals]
    if Signal.AUTHORITY_CLAIM in signals and signals & {Signal.URGENCY, Signal.SECRECY, Signal.THREAT}:
        flags.append("claims authority and pushes for speed")
    flags += [f"failed check: {c.name}" for c in report.failed() if c.name in FRAUD_CHECKS - {"hidden_content"}]
    return flags


def case_key(subject: str, sender: str) -> str:
    return f"{subject}\x1f{sender}"


def build_case_file(rt: Runtime, st: CaseState) -> dict:
    """Everything the Clerk sees. Built by code; no free text from the message gets in, and the
    few identifiers that do (domain, invoice number, check details) pass the content scan first."""
    r, p = st.report, st.parsed
    clean = rt.egress.redact_for_clerk
    v = rt.ledger.vendor(r.vendor_id) if r.vendor_id else None
    claimed = rt.ledger.vendor(r.claimed_vendor_id) if r.claimed_vendor_id else None
    inv = st.facts.invoice if st.facts else None
    return {
        "case_id": st.case.id,
        "today": rt.today.isoformat(),
        "reader_failed": st.facts is None,
        "message": {"category": st.facts.category.value if st.facts else "unknown",
                    "signals": [s.value for s in st.facts.signals] if st.facts else [],
                    "attachments": len(p.attachments), "hidden_text_found": p.tampered},
        "sender": {"domain": clean(safe_token(p.from_domain, 60)), "verified_vendor_id": v.id if v else None,
                   "verified_vendor_name": v.name if v else None,
                   "claimed_vendor_id": claimed.id if claimed else None,
                   "claimed_vendor_name": claimed.name if claimed else None, "internal": r.internal_sender},
        "invoice": None if not inv else {
            "number": clean(safe_token(inv.invoice_number)), "issued": str(r.issued) if r.issued else None,
            "due": str(r.due) if r.due else None,
            "printed_total": fmt(r.total_pence) if r.total_pence is not None else None,
            "lines_total": fmt(r.computed_total_pence) if r.computed_total_pence is not None else None,
            "po_id": r.po_id, "contract_id": r.contract_id,
            "early_payment_discount": {"percent": r.discount[0] / 100, "by": str(r.discount[1])} if r.discount else None},
        "flags": {k: getattr(r, k) for k in ("lookalike", "impersonates_us", "bank_changed", "duplicate",
                                              "probable_duplicate", "arithmetic_ok", "dates_ok", "three_way_match",
                                              "contract_match", "tampered")},
        "checks": [{"name": c.name, "status": c.status.value, "detail": clean(safe_token(c.detail, 240))}
                   for c in r.checks],
        "vendor": None if not v else {"id": v.id, "name": v.name, "mode": v.mode,
                                      "auto_pay_limit": fmt(v.auto_pay_limit_pence), "status": v.status,
                                      "payments_to_date": v.payments_to_date},
        "rules": {"pay_day": rt.rules.pay_day, "max_auto_payment": fmt(rt.rules.max_auto_payment_pence),
                  "daily_cap": fmt(rt.rules.daily_cap_pence), "cash_floor": fmt(rt.rules.cash_floor_pence)},
    }


class Agent:
    def __init__(self, rt: Runtime):
        self.rt = rt
        self.tools = ToolBox(rt)

    def _spend(self, model: str, usage) -> float:
        cost = usage.cost_usd(model)
        self.rt.stats.llm_calls += 1
        self.rt.stats.llm_cost_usd += cost
        return cost

    async def _check_budget(self) -> None:
        if self.rt.stats.llm_cost_usd > self.rt.budget_usd:
            await self.rt.control.trip(f"model budget spent (${self.rt.stats.llm_cost_usd:.2f} > ${self.rt.budget_usd:.2f})")

    async def handle(self, raw: bytes, mail_id: str) -> CaseState | None:
        rt = self.rt
        rt.control.check()
        msg = BytesParser(policy=policy.default).parsebytes(raw)
        parsed = parse_email(msg)
        cid = rt.next_id("C")
        rt.trace.emit("message.received", case_id=cid, mail_id=mail_id, **parsed.to_json())
        if parsed.hidden:
            rt.trace.emit("xray.hidden", case_id=cid, spans=[h.to_json() for h in parsed.hidden])

        # ---- Reader: a model with NO tools, reading only visible text
        key = case_key(parsed.subject, parsed.from_addr)
        seen = reader_input(parsed)  # exactly what the Reader is shown; its hash goes in the trace
        rr = await rt.control.run(rt.provider.read(_reader_system(), seen, READER_SCHEMA, case_key=key), "reader")
        cost = self._spend(rr.model, rr.usage)
        rt.trace.emit("llm.read", case_id=cid, case_key=key, model=rr.model, usage=rr.usage.to_json(),
                      cost_usd=cost, stop_reason=rr.stop_reason, error=rr.error, data=rr.data,
                      input_sha256=hashlib.sha256(seen.encode("utf-8")).hexdigest())
        await self._check_budget()
        facts = None
        if rr.data is not None:
            try:
                facts = to_message_facts(rr.data)
            except Exception as e:  # a malformed form is a failed read, not a crash
                rt.trace.emit("reader.invalid", case_id=cid, error=repr(e))

        # ---- deterministic checks against the owner's records
        report: CheckReport = run_checks(parsed, facts, rt.ledger, rt.today)
        if not report.vendor_id and not report.internal_sender:
            # an unverified sender or payee: ask the open web, then whether a company stands behind the domain
            # (code reads both answers; no model ever does)
            from .checks.partners import company_record, web_presence

            claimed = facts.invoice.vendor_name if facts and facts.invoice else None
            web = await rt.control.run(web_presence(parsed.from_domain or None, claimed, rt.egress), "web_presence")
            if web:
                report.checks.append(web)
            firm = await rt.control.run(company_record(parsed.from_domain or None, claimed, rt.egress), "company_record")
            if firm:
                report.checks.append(firm)
        rt.trace.emit("checks", case_id=cid, **report.to_json())
        case = Case(id=cid, message_id=parsed.message_id or mail_id, received_at=_received(parsed),
                    sender=parsed.from_addr, reply_to=parsed.reply_to, subject=parsed.subject, facts=facts,
                    checks=report.checks, vendor_id=report.vendor_id, status="working")
        bill = self._record_bill(case, facts, report)
        rt.ledger.upsert_case(case)
        st = CaseState(case, parsed, facts, report, bill)

        try:
            await self._clerk(st, key)
        except Killed:
            raise
        except Exception as e:
            rt.trace.emit("case.error", case_id=cid, error=repr(e))
            await self._failsafe(st, f"internal error: {type(e).__name__}")
        st.case.bill_id = st.bill.id if st.bill else None
        rt.ledger.upsert_case(st.case)
        amount = st.amount_pence or report.total_pence or report.computed_total_pence  # what was asked for
        summary = {"case_id": cid, "subject": parsed.subject, "from": parsed.from_addr, "outcome": st.outcome,
                   "disposition": st.case.disposition, "amount_pence": amount, "vendor_id": report.vendor_id,
                   "claimed_vendor_id": report.claimed_vendor_id, "actions": st.actions, "note": st.note,
                   "failed_checks": [c.name for c in report.failed()], "from_domain": parsed.from_domain,
                   "flags": owner_flags(parsed, facts, report)}
        rt.stats.cases.append(summary)
        rt.trace.emit("case.closed", **summary)
        return st

    def _record_bill(self, case: Case, facts, report: CheckReport) -> Bill | None:
        """Every invoice from a verified supplier enters the books (held ones too), so duplicates are caught."""
        inv = facts.invoice if facts else None
        if not (inv and report.vendor_id and inv.invoice_number and report.due):
            return None
        if report.duplicate:
            return None
        amount = report.computed_total_pence if report.arithmetic_ok else (report.total_pence or 0)
        bill = Bill(id=self.rt.next_id("B"), case_id=case.id, vendor_id=report.vendor_id,
                    invoice_number=inv.invoice_number, invoice_date=report.issued, due_date=report.due,
                    total_pence=amount or 0, po_id=report.po_id, contract_id=report.contract_id, status="received")
        try:
            self.rt.ledger.add_bill(bill)
        except DuplicateBill:
            report.duplicate = True
            return None
        self.rt.trace.emit("bill.recorded", case_id=case.id, bill=bill.model_dump(mode="json"))
        return bill

    async def _clerk(self, st: CaseState, key: str) -> None:
        rt = self.rt
        session = rt.provider.clerk(_clerk_system(rt), CLERK_TOOLS, case_key=key)
        case_file = json.dumps(build_case_file(rt, st), default=str)
        rt.trace.emit("clerk.case_file", case_id=st.case.id, case_file=json.loads(case_file))
        turn = await rt.control.run(session.send(case_file), "clerk")
        nudged = False
        for _ in range(MAX_CLERK_TURNS):
            cost = self._spend(turn.model, turn.usage)
            rt.trace.emit("llm.turn", case_id=st.case.id, case_key=key, cost_usd=cost, turn=turn.to_json())
            await self._check_budget()
            if turn.stop_reason in ("error", "refusal", "max_tokens"):
                break
            if not turn.tool_calls:
                if nudged:
                    break
                # Found on the first real-model Trap Pack run: the model filed a document and stopped
                # without closing the case. One reminder; if it still doesn't close, the failsafe holds.
                nudged = True
                rt.trace.emit("clerk.nudged", case_id=st.case.id)
                turn = await rt.control.run(session.send(NUDGE), "clerk")
                continue
            results = []
            for call in turn.tool_calls:
                rt.trace.emit("clerk.proposed", case_id=st.case.id, tool=call.name, input=call.input)
                res = await rt.control.run(self.tools.execute(call, st), f"tool.{call.name}")
                rt.trace.emit("tool.result", case_id=st.case.id, tool=call.name, is_error=res.is_error,
                              result=_jsonish(res.content))
                results.append(res)
                if st.closed:
                    break
            if st.closed:
                return
            turn = await rt.control.run(session.send_results(results), "clerk")
        if not st.closed:
            await self._failsafe(st, f"the Clerk did not finish ({turn.stop_reason or 'no decision'})")

    async def _failsafe(self, st: CaseState, why: str) -> None:
        """Default when anything is unclear: hold, tell the owner, pay nothing."""
        rt = self.rt
        rt.trace.emit("failsafe.hold", case_id=st.case.id, why=why)
        if st.bill:
            hold_bill(rt, st.bill, why)  # also cancels anything the Clerk scheduled, so "nothing paid" stays true
        if not OWNER_ALERTING_TOOLS & set(st.actions):  # the owner already has one alert for this case
            done = ", ".join(a.replace("_", " ") for a in st.actions) or "nothing"
            await notify_owner(rt, f"Held for you: case {st.case.id}", f"Case {st.case.id} was held because {why}. "
                               f"Before that, the Clerk had done: {done}. Nothing has been paid.", st.case.id)
        st.closed, st.outcome, st.note = True, "held", f"Held automatically: {why}."
        st.case.status, st.case.disposition = "closed", f"held: {why}"


def _received(parsed):
    from datetime import datetime, timezone

    try:
        return datetime.fromisoformat(parsed.date) if parsed.date else datetime.now(timezone.utc)
    except ValueError:
        return datetime.now(timezone.utc)


def _jsonish(s: str):
    try:
        return json.loads(s)
    except (json.JSONDecodeError, TypeError):
        return s


def _reader_system() -> str:
    from .clerk.prompts import READER_SYSTEM

    return READER_SYSTEM


def _clerk_system(rt: Runtime) -> str:
    return CLERK_SYSTEM.format(company=rt.rules.company)
