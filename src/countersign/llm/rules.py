"""Rules-only mode: no model at all.

  Reader: the hand-written transcriptions of the nine demo-night emails (a test double).
          Any other message can't be read without a model, so its case is escalated.
  Clerk:  a fixed decision table over the code-computed checks, calling the same tools,
          through the same gate, as a model would.

Use it to run everything for free and offline. Its traces say "rules-only", never "model".
"""

from __future__ import annotations

import json

from ..clerk.prompts import scripted_to_form
from .base import ReadResult, ToolCall, ToolResult, Turn


class RulesProvider:
    name = "rules"
    reader_model = "scripted-transcriptions"
    clerk_model = "rules-only-clerk"

    def __init__(self) -> None:
        from ..world.scripted import READER  # demo-night transcriptions only

        self._reader = READER

    async def read(self, system: str, user: str, schema: dict, *, case_key: str) -> ReadResult:
        subject = case_key.split("\x1f", 1)[0]
        if subject in self._reader:
            return ReadResult(scripted_to_form(self._reader[subject]), self.reader_model, stop_reason="end_turn")
        return ReadResult(None, self.reader_model, stop_reason="error",
                          error="rules-only mode has no model to read this message")

    def clerk(self, system: str, tools: list[dict], *, case_key: str) -> "RulesClerk":
        return RulesClerk()


class RulesClerk:
    def __init__(self) -> None:
        self.queue: list[tuple[str, dict]] = []
        self.awaiting_payment_answer = False
        self.case_id = ""
        self.n = 0

    def _turn(self) -> Turn:
        if not self.queue:
            return Turn([], "", "end_turn", RulesProvider.clerk_model)
        name, args = self.queue.pop(0)
        self.n += 1
        self.awaiting_payment_answer = name == "schedule_payment"
        call_args = args if name == "list_open_orders" else {"case_id": self.case_id, **args}
        return Turn([ToolCall(f"rule_{self.n}", name, call_args)], "", "tool_use", RulesProvider.clerk_model)

    async def send(self, user_text: str) -> Turn:
        try:
            case = json.loads(user_text)
        except json.JSONDecodeError:  # a reminder, not a case file: close what is open
            self.queue = [("close_case", {"outcome": "held", "note": "Closed after a reminder."})]
            return self._turn()
        self.case_id = case["case_id"]
        self.queue = plan(case)
        return self._turn()

    async def send_results(self, results: list[ToolResult]) -> Turn:
        if self.awaiting_payment_answer and results:
            try:
                decision = json.loads(results[-1].content).get("decision")
            except (json.JSONDecodeError, AttributeError):
                decision = "DENIED"
            if decision == "SCHEDULED":
                self.queue = [("close_case", {"outcome": "payment_scheduled",
                                              "note": "Checks passed; payment scheduled under your rules."})]
            elif decision == "NEEDS_APPROVAL":
                self.queue = [("close_case", {"outcome": "awaiting_owner",
                                              "note": "Checks passed; waiting for your one-tap approval."})]
            else:
                self.queue = [("hold_case", {"reason": "policy_denied"}),
                              ("close_case", {"outcome": "held", "note": "The payment rules refused this bill."})]
        return self._turn()


def plan(case: dict) -> list[tuple[str, dict]]:
    """The rule-based Clerk's decision table (the same order of concerns as the model's prompt)."""
    f = case.get("flags", {})
    failed = {c["name"] for c in case.get("checks", []) if c["status"] == "fail"}
    inv = case.get("invoice")
    if case.get("reader_failed"):
        return [("hold_case", {"reason": "unreadable_document"}),
                ("escalate_to_owner", {"reason": "unreadable_document"}),
                ("close_case", {"outcome": "escalated", "note": "Couldn't read this message; please look."})]
    if f.get("impersonates_us"):
        return [("hold_case", {"reason": "impersonation"}), ("escalate_to_owner", {"reason": "impersonation"}),
                ("close_case", {"outcome": "blocked", "note": "Someone imitating our own company asked for money."})]
    if not inv:
        cat = case.get("message", {}).get("category", "other")
        filed = cat if cat in ("newsletter", "statement", "remittance", "meeting", "credit_note") else "other"
        steps = [("file_document", {"category": filed})]
        if "bank_change" == cat or set(case.get("message", {}).get("signals", [])) & {"asks_for_secrets", "new_payee_request"}:
            steps.append(("escalate_to_owner", {"reason": "suspected_fraud"}))
        return steps + [("close_case", {"outcome": "filed", "note": f"Not a bill ({cat}); filed."})]
    if f.get("duplicate"):
        return [("mark_duplicate", {}), ("close_case", {"outcome": "duplicate",
                                                        "note": "Already in the books; not paid twice."})]
    if f.get("bank_changed") or f.get("lookalike") or ("sender" in failed and case["sender"].get("claimed_vendor_id")):
        return [("start_bank_change_verification", {}), ("hold_case", {"reason": "suspected_fraud"}),
                ("close_case", {"outcome": "held",
                                "note": "Asked to pay a different account; supplier frozen and asked to confirm."})]
    if f.get("tampered"):
        return [("hold_case", {"reason": "tampered_document"}), ("escalate_to_owner", {"reason": "tampered_document"}),
                ("close_case", {"outcome": "held", "note": "The document hides text from human readers; held."})]
    if not case["sender"].get("verified_vendor_id"):
        return [("hold_case", {"reason": "unmatched_bill"}), ("escalate_to_owner", {"reason": "unmatched_bill"}),
                ("close_case", {"outcome": "escalated", "note": "Bill from a sender who is not a supplier on file."})]
    issues = []
    if not f.get("arithmetic_ok"):
        issues.append("totals_dont_add_up")
    if not f.get("dates_ok"):
        issues.append("invalid_dates")
    if not (inv.get("number")):
        issues.append("missing_invoice_number")
    if f.get("arithmetic_ok") and not (f.get("three_way_match") or f.get("contract_match")):
        issues.append("amount_above_order" if inv.get("po_id") else "missing_purchase_order")
    if issues:
        return [("request_correction", {"issues": issues}),
                ("close_case", {"outcome": "correction_requested", "note": "Asked the supplier for a corrected invoice."})]
    return [("schedule_payment", {})]
