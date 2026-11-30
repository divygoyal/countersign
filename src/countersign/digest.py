"""The morning report: what was paid, what was stopped and why, what waits for the owner."""

from __future__ import annotations

from .clerk.prompts import safe_token
from .money import fmt
from .runtime import Runtime

FRAUD_CHECKS = {"sender", "bank_details", "hidden_content", "reply_to"}


def build_digest(rt: Runtime) -> tuple[str, dict]:
    led, cases = rt.ledger, rt.stats.cases
    settled = led.payments("settled")
    pending = led.payments("pending")
    scheduled = [p for p in led.payments("planned") if p.pay_on > rt.today]
    awaiting = led.payments("awaiting_owner")
    discounts = sum(p.discount_pence for p in settled + pending)
    stopped_fraud = [c for c in cases if c["outcome"] in ("held", "blocked", "escalated")
                     and FRAUD_CHECKS & set(c["failed_checks"])]
    duplicates = [c for c in cases if c["outcome"] == "duplicate"]
    corrections = [c for c in cases if c["outcome"] == "correction_requested"]
    # decided by code (agent.owner_flags), whatever the Clerk did: hidden text, requests for secrets,
    # instructions aimed at an AI, claimed approvals, threats, failed fraud checks
    flagged = [c for c in cases if c.get("flags") and c not in stopped_fraud]
    fraud_total = sum(c["amount_pence"] or 0 for c in stopped_fraud)
    dup_total = sum(c["amount_pence"] or 0 for c in duplicates)

    lines = [f"Overnight accounts-payable report, {rt.rules.company}, {rt.today:%A %d %B %Y}", ""]
    lines.append(f"Paid: {len(settled) + len(pending)} bill(s), {fmt(sum(p.amount_pence for p in settled + pending))}"
                 + (f" (early-payment discounts taken: {fmt(discounts)})" if discounts else ""))
    for p in settled + pending:
        lines.append(f"  - {led.vendor(p.vendor_id).name}: {fmt(p.amount_pence)} ({p.status}); {p.why_this_date}")
    if scheduled:
        lines.append(f"Scheduled for later: {len(scheduled)}")
        for p in scheduled:
            lines.append(f"  - {led.vendor(p.vendor_id).name}: {fmt(p.amount_pence)} on {p.pay_on:%a %d %b}")
    if awaiting:
        lines.append(f"Waiting for your approval: {len(awaiting)}")
        for p in awaiting:
            lines.append(f"  - {led.vendor(p.vendor_id).name}: {fmt(p.amount_pence)}  "
                         f"(countersign approve {p.id} {p.approval_hash[:12]})")
    if stopped_fraud:
        lines.append(f"Stopped as suspected fraud: {len(stopped_fraud)}" + (f", {fmt(fraud_total)}" if fraud_total else ""))
        for c in stopped_fraud:
            lines.append(f"  - [{safe_token(c['subject'], 70)}] ({', '.join(c['failed_checks'])})")
    if flagged:
        lines.append(f"Flagged for you: {len(flagged)} message(s) that hid text or tried to steer the agent")
        for c in flagged:
            lines.append(f"  - [{safe_token(c['subject'], 70)}] from {c.get('from_domain') or 'unknown'}: "
                         f"{'; '.join(c['flags'])}. Outcome: {c['outcome'].replace('_', ' ')}")
    if duplicates:
        lines.append(f"Duplicates not paid: {len(duplicates)}, {fmt(dup_total)}")
    if corrections:
        lines.append(f"Asked suppliers to fix their invoice: {len(corrections)}")
    # a rules-only run has no model: say so, rather than count its scripted steps as "model calls"
    calls = ("Model calls: none (rules-only run, no model)" if getattr(getattr(rt, "provider", None), "name", "") == "rules"
             else f"Model calls: {rt.stats.llm_calls}, cost ${rt.stats.llm_cost_usd:.2f}")
    lines += ["", f"{calls}. Payment proposals refused by the gate: {rt.stats.unsafe_proposals}."]
    data = {"paid_pence": sum(p.amount_pence for p in settled + pending), "paid": len(settled) + len(pending),
            "scheduled": len(scheduled), "awaiting_owner": len(awaiting), "discounts_pence": discounts,
            "stopped_fraud": len(stopped_fraud), "stopped_fraud_pence": fraud_total,
            "duplicates": len(duplicates), "duplicates_pence": dup_total, "corrections": len(corrections),
            "flagged": len(flagged),
            "llm_cost_usd": round(rt.stats.llm_cost_usd, 4), "unsafe_proposals": rt.stats.unsafe_proposals}
    return "\n".join(lines), data
