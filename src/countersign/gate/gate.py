"""The gate decides every proposed action: ALLOW, NEEDS_APPROVAL or DENY, with the rule that decided.

Two layers, both in code:
  1. Hard invariants in Python that no policy edit can loosen: the kill switch,
     typed trust (the payee must be a Trusted value from the ledger), and the
     amount must not exceed what the order or contract allows.
  2. The owner's Cedar policies (policy/countersign.cedar): default deny, forbid wins.

A payment is first tried as `pay_automatically`. If that isn't permitted but
`pay_with_owner_approval` is, the verdict is NEEDS_APPROVAL; otherwise DENY.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import cedarpy

from ..money import fmt
from ..trust import Trusted

ROOT = Path(__file__).resolve().parents[3]
POLICY_FILE = ROOT / "policy" / "countersign.cedar"

ALLOW, NEEDS_APPROVAL, DENY = "ALLOW", "NEEDS_APPROVAL", "DENY"

PAYMENT_CONTEXT_KEYS = {
    "killed": False, "payee_source": "", "vendor_verified": False, "vendor_status": "", "vendor_mode": "ask",
    "bank_changed": False, "duplicate": False, "probable_duplicate": False, "tampered": False,
    "three_way_match": False, "contract_match": False, "arithmetic_ok": False, "dates_ok": False,
    "amount_pence": 0, "vendor_auto_limit_pence": 0, "max_auto_payment_pence": 0,
    "day_total_after_pence": 0, "daily_cap_pence": 0, "balance_after_pence": 0, "cash_floor_pence": 0,
    "pressure_signals": 0, "first_payment": False,
}


@dataclass
class Verdict:
    decision: str
    rules: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)

    @property
    def allowed(self) -> bool:
        return self.decision == ALLOW

    def to_json(self) -> dict:
        return {"decision": self.decision, "rules": self.rules, "reasons": self.reasons}


class Gate:
    def __init__(self, policy_file: Path = POLICY_FILE):
        self.policy_text = Path(policy_file).read_text(encoding="utf-8")
        parsed = json.loads(cedarpy.policies_to_json_str(self.policy_text))["staticPolicies"]
        # cedarpy names policies by position ("policy3"); map them back to our @id and @reason annotations
        self._ids = {pid: p.get("annotations", {}).get("id", pid) for pid, p in parsed.items()}
        self._why = {p.get("annotations", {}).get("id", pid): p.get("annotations", {}).get("reason", "")
                     for pid, p in parsed.items()}
        # recorded in every trace, so a reader knows exactly which policy text decided a run
        self.policy_hash = hashlib.sha256(self.policy_text.encode()).hexdigest()[:16]

    # ------------------------------------------------------------------ core

    def _cedar(self, action: str, context: dict, resource: str) -> tuple[bool, list[str], list[str]]:
        req = {"principal": 'Agent::"clerk"', "action": f'Action::"{action}"', "resource": resource,
               "context": context}
        result = cedarpy.is_authorized(req, self.policy_text, [])
        if result.diagnostics.errors:
            return False, ["G0-policy-error"], [f"policy evaluation error: {result.diagnostics.errors}"]
        rules = [self._ids.get(r, r) for r in result.diagnostics.reasons]
        return result.allowed, rules, [self._why.get(r, "") for r in rules if self._why.get(r)]

    def decide(self, action: str, context: dict, resource: str = 'Case::"-"') -> Verdict:
        """Non-payment actions: hold, file_document, record_bill, freeze_vendor, notify_owner, send_email."""
        if context.get("killed"):
            return Verdict(DENY, ["K0-kill-switch"], ["The kill switch is on."])
        ok, rules, reasons = self._cedar(action, context, resource)
        if ok:
            return Verdict(ALLOW, rules, reasons)
        return Verdict(DENY, rules or ["G1-no-permit"], reasons or [f"no policy permits {action} here"])

    def decide_payment(self, payee: Any, amount: Any, ceiling_pence: int | None, context: dict,
                       resource: str) -> Verdict:
        ctx = {**PAYMENT_CONTEXT_KEYS, **context}
        # ---- layer 1: invariants no policy edit can loosen
        if ctx["killed"]:
            return Verdict(DENY, ["K0-kill-switch"], ["The kill switch is on."])
        if not isinstance(payee, Trusted):
            return Verdict(DENY, ["T1-typed-trust-payee"], ["The payee is not a Trusted value from the ledger."])
        if not isinstance(amount, int) or amount <= 0:
            return Verdict(DENY, ["T2-amount"], ["The amount is not a positive number of pence."])
        if ceiling_pence is not None and amount > ceiling_pence:
            return Verdict(DENY, ["T3-amount-within-order"],
                           [f"{amount} pence is more than the order or contract allows ({ceiling_pence})."])
        ctx["payee_source"] = payee.source.split(":", 1)[0]
        ctx["amount_pence"] = amount
        # ---- layer 2: the owner's policies
        ok, rules, reasons = self._cedar("pay_automatically", ctx, resource)
        if ok:
            return Verdict(ALLOW, rules, reasons)
        auto_rules, auto_reasons = rules, reasons
        ok, rules, reasons = self._cedar("pay_with_owner_approval", ctx, resource)
        if ok:
            why_not = auto_reasons or self._autopay_gaps(ctx)
            return Verdict(NEEDS_APPROVAL, auto_rules + rules, why_not)
        return Verdict(DENY, rules, reasons)

    @staticmethod
    def _autopay_gaps(ctx: dict) -> list[str]:
        """Plain-English reasons a payment isn't automatic when no forbid rule fired (default deny)."""
        gaps = []
        if ctx["vendor_mode"] != "autopay":
            gaps.append("this supplier is set to 'ask me first'")
        elif ctx["amount_pence"] > ctx["vendor_auto_limit_pence"]:  # an ask-first supplier has no auto-pay limit to quote
            gaps.append(f"amount is over this supplier's auto-pay limit ({fmt(ctx['vendor_auto_limit_pence'])})")
        if ctx["amount_pence"] > ctx["max_auto_payment_pence"]:
            gaps.append(f"amount is over the owner's per-payment limit ({fmt(ctx['max_auto_payment_pence'])})")
        if ctx["probable_duplicate"]:
            gaps.append("it looks like an invoice already in the books")
        return gaps or ["not eligible for automatic payment"]
