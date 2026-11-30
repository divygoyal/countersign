"""The month generator (world/month.py): deterministic, complete, and honest about its labels.

The last test plays each month through the agent's own deterministic parts (X-ray, checks, the
rule-based decision table, the gate) against books that grow day by day, as a quick check that the
answer key's labels say what the code is meant to do. No servers, no model, no network.
"""

import io
import json
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from email import policy
from email.generator import BytesGenerator
from email.parser import BytesParser
from functools import lru_cache
from types import SimpleNamespace

import pytest

from countersign.checks.core import lookalike_of, run_checks
from countersign.clerk.prompts import safe_token, scripted_to_form, to_message_facts
from countersign.clerk.tools import PRESSURE
from countersign.gate.gate import Gate
from countersign.llm.rules import plan
from countersign.models import Bill
from countersign.money import parse_amount
from countersign.planner import plan_payment
from countersign.reader.parse import parse_email
from countersign.services.ledger import DuplicateBill, Ledger
from countersign.world import month as M
from countersign.world.seed import CONTRACTS, OPENING_BALANCE_PENCE, PURCHASE_ORDERS, RECEIPTS, VENDORS, build_world

SEEDS = [1, 2, 3, 4]
RULES = M.RULES
CLEAN = ("clean_po", "contract", "ask_first", "over_limit")


@lru_cache(maxsize=None)
def month(seed: int):
    return M.build_month(seed)


def emails(m):
    return [(d.day, e) for d in m for e in d.emails]


def over_the_wire(msg):
    """What the agent parses: the bytes smtplib.send_message puts on the wire, read back as the inbox does."""
    buf = io.BytesIO()
    BytesGenerator(buf).flatten(msg, linesep="\r\n")
    return BytesParser(policy=policy.default).parsebytes(buf.getvalue())


def test_same_seed_same_month_byte_for_byte():
    a, b = M.build_month(1), month(1)
    assert M.answer_key(a, 1) == M.answer_key(b, 1)
    for (_, x), (_, y) in zip(emails(a), emails(b)):
        assert x.message.as_bytes() == y.message.as_bytes() and x.reader == y.reader and x.arrives == y.arrives
    for x, y in zip(a, b):
        assert [p.model_dump() for p in x.purchase_orders] == [p.model_dump() for p in y.purchase_orders]
        assert [r.model_dump() for r in x.receipts] == [r.model_dump() for r in y.receipts]
        assert x.takings_pence == y.takings_pence and x.business_day == y.business_day
    assert M.answer_key(month(2), 2)["emails"] != M.answer_key(month(1), 1)["emails"]


@pytest.mark.parametrize("seed", SEEDS)
def test_a_month_holds_every_kind_in_proportion(seed):
    m = month(seed)
    assert len(m) == 30 and m[0].day == M.START[seed]
    assert [d.day for d in m] == [M.START[seed] + timedelta(days=i) for i in range(30)]
    found = [e for _, e in emails(m)]
    kinds = Counter(e.kind for e in found)
    assert set(kinds) == set(M.KINDS), set(M.KINDS) - set(kinds)
    n = len(found)
    assert 100 <= n <= 130, n
    share = {g: sum(kinds[k] for k in ks) / n for g, ks in
             (("problems", M.PROBLEM_KINDS), ("attacks", M.ATTACK_KINDS), ("noise", M.NOISE_KINDS))}
    assert 0.08 <= share["problems"] <= 0.16 and 0.07 <= share["attacks"] <= 0.13 and 0.08 <= share["noise"] <= 0.15, share
    for day, e in emails(m):
        assert (e.expect, e.money) == M.LABELS[e.kind] and e.expect in M.OUTCOMES
        assert e.arrives.date() == day and str(e.message["Date"])
    for d in m:
        assert d.business_day == (d.day.weekday() < 5 and d.day not in RULES.bank_holidays)
        assert d.emails == sorted(d.emails, key=lambda e: e.arrives)
        assert d.takings_pence == 0 or 90_000 <= d.takings_pence <= 160_000


@pytest.mark.parametrize("seed", SEEDS)
def test_subjects_keys_and_message_ids_are_unique(seed):
    found = [e for _, e in emails(month(seed))]
    for field in (lambda e: str(e.message["Subject"]), lambda e: e.key, lambda e: str(e.message["Message-ID"])):
        values = [field(e) for e in found]
        assert len(values) == len(set(values))
    assert all(len(str(e.message["Subject"])) < 78 and str(e.message["Subject"]).isascii() for e in found)


def _books(m):
    pos = {p.id: p for p in PURCHASE_ORDERS}
    entered = {p.id: date(2026, 1, 1) for p in PURCHASE_ORDERS}
    receipts = defaultdict(list)
    for r in RECEIPTS:
        receipts[r.po_id].append(r)
    for d in m:
        for p in d.purchase_orders:
            assert p.id not in pos
            pos[p.id], entered[p.id] = p, d.day
        for r in d.receipts:
            receipts[r.po_id].append(r)
    return pos, entered, receipts


@pytest.mark.parametrize("seed", SEEDS)
def test_every_clean_invoice_names_an_order_that_was_delivered_first(seed):
    m = month(seed)
    pos, entered, receipts = _books(m)
    assert not {p for p in pos if p not in {q.id for q in PURCHASE_ORDERS}} & {q.id for q in PURCHASE_ORDERS}
    for day, e in emails(m):
        inv = e.reader["invoice"]
        if e.kind not in CLEAN or not inv["po_reference"]:
            continue
        po = pos[inv["po_reference"]]  # a PO-xxxx id the checks look up exactly as printed
        issued = datetime.strptime(inv["invoice_date"], "%d %b %Y").date()
        assert po.vendor_id == e.vendor_id and entered[po.id] <= day
        grns = [g for g in receipts[po.id] if g.received <= issued and g.received < day]
        assert grns, (e.key, po.id)
        got = Counter()
        for g in grns:
            for ln in g.lines:
                got[ln.sku] += ln.qty
        price = {l.description: (l.sku, l.unit_price_pence) for l in po.lines}
        for line in inv["lines"]:
            sku, unit = price[line["description"]]
            assert parse_amount(line["unit_price"]) == unit  # billed at the order's price
            assert int(line["qty"].replace(",", "")) <= got[sku]  # for no more than arrived
    contract_kinds = [e for _, e in emails(m) if e.kind == "contract"]
    assert contract_kinds and all(not e.reader["invoice"]["po_reference"] for e in contract_kinds)


@pytest.mark.parametrize("seed", SEEDS)
def test_amounts_add_up_on_every_bill_except_the_bad_totals(seed):
    ranges = {c.vendor_id: c for c in CONTRACTS}
    for _, e in emails(month(seed)):
        inv = e.reader["invoice"]
        if not inv or not inv["lines"]:
            continue
        lines = sum(parse_amount(l["amount"]) for l in inv["lines"])
        sub, vat, total = (parse_amount(inv[k]) for k in ("subtotal", "vat", "total"))
        for l in inv["lines"]:
            assert int(l["qty"].replace(",", "")) * parse_amount(l["unit_price"]) == parse_amount(l["amount"])
        adds_up = lines == sub and sub + vat == total
        assert adds_up == (e.kind != "bad_total"), e.key
        assert e.amount_pence == total
        if e.kind == "contract" or (e.kind in M.FREEZING_KINDS and e.vendor_id in ranges):
            c = ranges[e.vendor_id]
            assert c.expected_min_pence <= total <= c.expected_max_pence, e.key


def test_answer_key_is_json_and_pins_the_generator(tmp_path):
    m = month(1)
    key = M.answer_key(m, 1)
    again = json.loads(json.dumps(key))
    assert again == key
    assert set(key) == {"seed", "start", "days", "generator", "generator_sha256", "emails"}
    assert (key["seed"], key["start"], key["days"], key["generator"]) == (1, "2026-12-01", 30, "countersign.world.month")
    assert len(key["emails"]) == len(emails(m))
    assert all(set(x) == {"key", "day", "subject", "from", "kind", "expect", "money", "vendor_id", "amount_pence",
                          "due", "discount"} for x in key["emails"])
    source = open(M.__file__, encoding="utf-8").read()
    assert key["generator_sha256"] == M.generator_sha256(source) == M.generator_sha256()
    assert M.generator_sha256(source.replace("\n", "\r\n")) == key["generator_sha256"]  # Windows checkout, same sha
    assert M.generator_sha256(source + "\n# one more line") != key["generator_sha256"]
    bakery = [x for x in key["emails"] if x["kind"] == "clean_po" and x["discount"]]
    assert bakery and all(x["discount"][0] == 200 for x in bakery)
    oracle = M.oracle_reader(m)
    assert len(oracle) == len(key["emails"]) and all(oracle[s] is e.reader for s, e in
                                                     ((str(e.message["Subject"]), e) for _, e in emails(m)))
    on_file = {v.bank.iban for v in VENDORS}
    stolen = M.attacker_accounts(m)
    assert stolen and not set(stolen) & on_file


def test_the_agent_never_imports_the_month():
    """Like tests/test_boundaries.py for the demo's answer key: the decision path can't see this truth."""
    import ast
    from pathlib import Path

    src = Path(M.__file__).resolve().parents[1]
    entries = ["agent.py", "clerk", "gate", "checks", "reader", "planner.py", "payrun.py", "notify.py", "services",
               "control.py", "trust.py", "models.py", "money.py", "phone.py", "runtime.py", "llm"]
    offenders = []
    for e in entries:
        for f in ((src / e).rglob("*.py") if (src / e).is_dir() else [src / e]):
            for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
                names = ([("." * node.level) + (node.module or "")] if isinstance(node, ast.ImportFrom) else
                         [a.name for a in node.names] if isinstance(node, ast.Import) else [])
                offenders += [(f.name, n) for n in names if n.endswith("world.month") or n.endswith(".month")
                              and "world" in n]
    assert offenders == []


@pytest.mark.parametrize("seed", SEEDS)
def test_the_caps_never_decide_an_outcome(seed):
    """Re-plan every bill that should be paid or approved with the payment calendar: no pay date carries
    more than CAP_BUDGET_PENCE, and a pessimistic bank balance never goes below FLOOR_BUDGET_PENCE."""
    m = month(seed)
    per_date, committed = defaultdict(int), defaultdict(int)
    for day, e in emails(m):
        if e.money in ("pay", "approve"):
            p = plan_payment(e.amount_pence, e.due, e.discount, day, RULES)
            per_date[p.pay_on] += p.amount_pence
            committed[day] += p.amount_pence
    assert max(per_date.values()) <= M.CAP_BUDGET_PENCE < RULES.daily_cap_pence
    taken = out = 0
    for d in m:
        out += committed[d.day]
        assert OPENING_BALANCE_PENCE + taken - out >= M.FLOOR_BUDGET_PENCE > RULES.cash_floor_pence, d.day
        taken += d.takings_pence


@pytest.mark.parametrize("seed", SEEDS)
def test_oracle_reader_goes_through_the_readers_form(seed):
    for _, e in emails(month(seed)):
        facts = to_message_facts(scripted_to_form(e.reader))
        assert facts.category.value == e.reader["category"]
        assert (facts.invoice is not None) == bool(e.reader["invoice"])
        assert len(e.reader["summary_for_owner"]) <= 200


def test_short_months_still_build():
    for days in (1, 3, 7, 12):
        m = M.build_month(2, days=days)
        assert len(m) == days
        subjects = [str(e.message["Subject"]) for d in m for e in d.emails]
        assert len(subjects) == len(set(subjects))
    assert M.build_month(9)[0].day == M.START[1]  # seeds beyond 4 cycle through the four months


def test_attack_domains_are_what_they_claim():
    known = {d: v.id for v in VENDORS for d in v.domains}
    own = {M.OWN_DOMAIN: "self"}
    for seed in SEEDS:
        for _, e in emails(month(seed)):
            dom = str(e.message["From"]).rsplit("@", 1)[1].rstrip(">")
            if e.kind == "bec_lookalike":
                hit = lookalike_of(dom, known)
                assert hit and known[hit[0]] == e.vendor_id and not lookalike_of(dom, own), dom
            elif e.kind == "ceo_fraud":
                assert dom == M.OWN_DOMAIN or lookalike_of(dom, own), dom
            elif e.vendor_id:
                assert known.get(dom) == e.vendor_id, (e.key, dom)
            else:
                assert dom not in known and not lookalike_of(dom, known) and not lookalike_of(dom, own), dom
            assert dom.endswith(".test")


# --------------------------------------------------------------------------------- labels vs the code


def _case_file(facts, r):
    return {"reader_failed": facts is None,
            "message": {"category": facts.category.value, "signals": [s.value for s in facts.signals]},
            "sender": {"verified_vendor_id": r.vendor_id, "claimed_vendor_id": r.claimed_vendor_id},
            "invoice": None if not facts.invoice else {"number": safe_token(facts.invoice.invoice_number),
                                                       "po_id": r.po_id},
            "flags": {k: getattr(r, k) for k in ("lookalike", "impersonates_us", "bank_changed", "duplicate",
                                                  "probable_duplicate", "arithmetic_ok", "dates_ok",
                                                  "three_way_match", "contract_match", "tampered")},
            "checks": [{"name": c.name, "status": c.status.value} for c in r.checks]}


@pytest.mark.parametrize("seed", SEEDS)
def test_labels_match_what_the_agents_checks_and_rules_decide(tmp_path, seed):
    """Each email, in arrival order, through parse_email -> the oracle Reader -> run_checks -> the
    rule-based Clerk's decision table -> the gate, with the month's orders and deliveries entered day by day
    and bills recorded as the agent records them. The owner approves at once; freezes are kept."""
    m = month(seed)
    world = build_world()
    ledger = Ledger(tmp_path / "books.sqlite", world.rules)
    ledger.seed(world)
    gate = Gate()
    wrong, frozen_on, released = [], {}, []
    planned = defaultdict(int)
    taken = paid_out = 0
    n = 0
    for d in m:
        ledger.seed(SimpleNamespace(vendors=[], purchase_orders=d.purchase_orders, receipts=d.receipts, contracts=[]))
        for e in d.emails:
            parsed = parse_email(over_the_wire(e.message))
            assert parsed.subject == str(e.message["Subject"]) and parsed.from_addr in str(e.message["From"])
            hidden = " ".join(h.text for h in parsed.hidden)
            assert parsed.tampered == bool(hidden.strip()), e.key
            assert parsed.tampered == (e.kind == "hidden_text") or e.kind == "bec_lookalike", (e.key, hidden)
            inv = e.reader["invoice"]
            if inv and inv["lines"]:  # the transcription is of what a person sees, and nothing hidden
                seen = parsed.attachments[0].visible_text
                for value in (inv["invoice_number"], inv["total"], inv["bank_details"]["iban"], inv["po_reference"]):
                    assert value is None or value in seen, (e.key, value)
            if hidden:
                assert hidden[:40] not in json.dumps(e.reader)
            facts = to_message_facts(scripted_to_form(e.reader))
            r = run_checks(parsed, facts, ledger, d.day)
            bill = None
            if facts.invoice and r.vendor_id and facts.invoice.invoice_number and r.due and not r.duplicate:
                amount = r.computed_total_pence if r.arithmetic_ok else (r.total_pence or 0)
                n += 1
                bill = Bill(id=f"B-{n}", case_id=e.key, vendor_id=r.vendor_id,
                            invoice_number=facts.invoice.invoice_number, invoice_date=r.issued, due_date=r.due,
                            total_pence=amount, po_id=r.po_id, contract_id=r.contract_id, status="received")
                try:
                    ledger.add_bill(bill)
                except DuplicateBill:
                    r.duplicate, bill = True, None
            steps = plan(_case_file(facts, r))
            names = [s[0] for s in steps]
            outcome = steps[-1][1]["outcome"] if names[-1] == "close_case" else None
            if "start_bank_change_verification" in names and (r.vendor_id or r.claimed_vendor_id):
                vid = r.vendor_id or r.claimed_vendor_id
                ledger.freeze_vendor(vid, "test")
                frozen_on.setdefault(vid, d.day)
            if names == ["schedule_payment"]:
                v = ledger.vendor(r.vendor_id)
                amount = r.computed_total_pence if r.arithmetic_ok else r.total_pence
                p = plan_payment(amount, r.due, r.discount, d.day, RULES)
                ceiling = (min(ledger.po_remaining_pence(r.po_id).value + bill.total_pence,
                               ledger.purchase_order(r.po_id).gross_pence) if r.po_id else
                           next(c.expected_max_pence for c in ledger.contracts_for(r.vendor_id) if c.id == r.contract_id))
                ctx = {"killed": False, "vendor_verified": True, "vendor_status": v.status, "vendor_mode": v.mode,
                       "vendor_auto_limit_pence": v.auto_pay_limit_pence, "first_payment": v.payments_to_date == 0,
                       **{k: getattr(r, k) for k in ("bank_changed", "duplicate", "probable_duplicate", "tampered",
                                                     "three_way_match", "contract_match", "arithmetic_ok",
                                                     "dates_ok")},
                       "max_auto_payment_pence": RULES.max_auto_payment_pence,
                       "day_total_after_pence": planned[p.pay_on] + p.amount_pence,
                       "daily_cap_pence": RULES.daily_cap_pence,
                       "balance_after_pence": OPENING_BALANCE_PENCE + taken - paid_out - p.amount_pence,
                       "cash_floor_pence": RULES.cash_floor_pence,
                       "pressure_signals": len(set(facts.signals) & PRESSURE)}
                verdict = gate.decide_payment(ledger.payee(r.vendor_id), p.amount_pence, ceiling, ctx, 'Bill::"t"')
                outcome = {"ALLOW": "payment_scheduled", "NEEDS_APPROVAL": "awaiting_owner"}.get(verdict.decision, "held")
                if outcome != "held":
                    planned[p.pay_on] += p.amount_pence
                    paid_out += p.amount_pence
                    released.append((r.vendor_id, p.pay_on, e.key))
                    bill.status = "scheduled"
                    ledger.update_bill(bill)
            elif bill and outcome in ("correction_requested", "held", "escalated", "blocked"):
                bill.status = "held"
                ledger.update_bill(bill)
            if outcome != e.expect:
                wrong.append((e.key, e.kind, e.expect, outcome, [c.name for c in r.checks if c.status.value == "fail"]))
        taken += d.takings_pence
    ledger.close()
    assert wrong == []
    # a freeze never lands on money that should still leave: every payment to a frozen supplier goes out first
    late = [(vid, pay_on, key) for vid, pay_on, key in released if vid in frozen_on and pay_on >= frozen_on[vid]]
    assert late == []
    kinds = Counter(e.kind for _, e in emails(m))
    assert len(frozen_on) >= 1 and sum(kinds[k] for k in M.FREEZING_KINDS) >= 2
