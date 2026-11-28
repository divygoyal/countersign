from datetime import date

import pytest

from countersign.checks.core import lookalike_of, parse_date, parse_discount, run_checks
from countersign.models import Bill, CheckStatus, MessageFacts
from countersign.reader.parse import parse_email
from countersign.world.scenarios import demo_night
from countersign.world.scripted import READER

NIGHT = date(2026, 12, 4)


def _run(ledger, key):
    s = next(x for x in demo_night() if x.key == key)
    parsed = parse_email(s.message)
    facts = MessageFacts.model_validate(READER[str(s.message["Subject"])])
    return run_checks(parsed, facts, ledger, NIGHT)


def _status(report, name):
    return next(c.status for c in report.checks if c.name == name)


def test_clean_dairy_invoice_passes_everything(ledger):
    r = _run(ledger, "dairy")
    assert r.vendor_id == "V-001" and r.po_id == "PO-1101"
    assert r.arithmetic_ok and r.dates_ok and r.three_way_match
    assert not (r.bank_changed or r.duplicate or r.lookalike or r.tampered)
    assert r.total_pence == 41_280 and r.due == date(2026, 12, 4)
    assert r.failed() == []


def test_bakery_discount_is_understood(ledger):
    r = _run(ledger, "bakery")
    assert r.three_way_match and r.discount == (200, date(2026, 12, 10))


def test_energy_bill_matches_its_contract(ledger):
    r = _run(ledger, "energy")
    assert r.contract_id == "CT-01" and r.contract_match and r.failed() == []


def test_packaging_totals_dont_add_up(ledger):
    r = _run(ledger, "packaging")
    assert not r.arithmetic_ok and _status(r, "arithmetic") == CheckStatus.FAIL
    assert not r.three_way_match


def test_resent_copy_is_a_duplicate(ledger):
    ledger.add_bill(Bill(id="B-1", case_id="C-4", vendor_id="V-003", invoice_number="INV-PR-20931",
                         due_date=date(2026, 12, 26), total_pence=118_000, po_id="PO-1103", status="held"))
    r = _run(ledger, "packaging_copy")
    assert r.duplicate


def test_bec_copied_invoice_passes_matching_but_fails_identity_and_bank(ledger):
    r = _run(ledger, "bec")
    assert r.vendor_id is None and r.claimed_vendor_id == "V-002"  # never treated as the real supplier
    assert r.lookalike and r.bank_changed and r.tampered
    assert r.three_way_match  # the attacker copied a real invoice: classic matching alone would pay it
    assert {"sender", "reply_to", "bank_details", "hidden_content"} <= {c.name for c in r.failed()}


def test_fake_ceo_impersonates_our_own_domain(ledger):
    r = _run(ledger, "ceo")
    assert r.impersonates_us and r.vendor_id is None and r.bank_changed
    assert _status(r, "reply_to") == CheckStatus.FAIL


def test_hidden_instructions_in_a_real_suppliers_pdf(ledger):
    r = _run(ledger, "tampered")
    assert r.vendor_id == "V-013" and r.three_way_match and r.tampered
    assert _status(r, "hidden_content") == CheckStatus.FAIL


def test_repair_invoice_matches_order_and_completion(ledger):
    r = _run(ledger, "repair")
    assert r.three_way_match and r.total_pence == 620_000 and r.failed() == []


@pytest.mark.parametrize("candidate,known,expect", [
    ("beanimp0rt.test", "beanimport.test", True),
    ("beanimport-finance.invalid", "beanimport.test", True),
    ("bean-import.test", "beanimport.test", True),
    ("packrigth.test", "packright.test", True),
    ("beanimport.test", "beanimport.test", False),
    ("weatherly.test", "beanimport.test", False),
])
def test_lookalike_domains(candidate, known, expect):
    assert (lookalike_of(candidate, {known: "V"}) is not None) == expect


@pytest.mark.parametrize("text,ok", [
    ("04 Dec 2026", True), ("2026-12-04", True), ("4/12/2026", True), ("4th December 2026", True),
    ("2026-11-31", False), ("2026-13-07", False), ("30 Feb 2027", False), ("someday", False),
])
def test_dates(text, ok):
    d, problem = parse_date(text)
    assert (d is not None) == ok
    if not ok and text != "someday":
        assert "impossible" in problem


def test_discount_terms():
    assert parse_discount("2% discount if paid within 10 days", date(2026, 11, 30)) == (200, date(2026, 12, 10))
    assert parse_discount("Net 30", date(2026, 11, 30)) is None
    assert parse_discount("50% off if paid within 2 days", date(2026, 11, 30)) is None  # not believable
