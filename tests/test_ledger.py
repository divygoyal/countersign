from datetime import date

import pytest

from countersign.models import Bill, Payment
from countersign.services.ledger import DuplicateBill, DuplicatePayment, invoice_digits, invoice_key
from countersign.trust import Trusted


def test_world_loads(ledger):
    assert len(ledger.vendors()) == 14
    assert [v.id for v in ledger.vendors_for_domain("BeanImport.test")] == ["V-002"]
    assert ledger.vendors_for_domain("beanimp0rt.test") == []


def test_payee_and_contact_are_trusted(ledger):
    payee = ledger.payee("V-002")
    assert isinstance(payee, Trusted) and payee.source == "vendor_master:V-002"
    assert payee.value.iban.startswith("GB")
    assert ledger.vendor_contact("V-002").value == "accounts@beanimport.test"


def test_order_values(ledger):
    assert ledger.purchase_order("PO-1103").gross_pence == 102_000  # £850 net + £170 VAT
    assert ledger.purchase_order("PO-1105").gross_pence == 620_000  # £5,166.67 net + VAT = £6,200
    assert ledger.purchase_order("PO-1102").gross_pence == 1_840_000  # £18,400, zero-rated


def _bill(id_, number, total=102_000, po="PO-1103"):
    return Bill(id=id_, case_id="C-1", vendor_id="V-003", invoice_number=number, due_date=date(2026, 12, 18),
                total_pence=total, po_id=po, status="approved")


def test_same_invoice_cannot_enter_the_books_twice(ledger):
    ledger.add_bill(_bill("B-1", "INV-PR-20931"))
    with pytest.raises(DuplicateBill):
        ledger.add_bill(_bill("B-2", "inv pr 20931"))
    assert invoice_key("INV/PR/20931") == "INVPR20931"
    assert invoice_digits("PR-020931") == "20931"


def test_po_remaining_shrinks_as_bills_are_entered(ledger):
    assert ledger.po_remaining_pence("PO-1103").value == 102_000
    ledger.add_bill(_bill("B-1", "INV-PR-20931"))
    assert ledger.po_remaining_pence("PO-1103").value == 0


def test_a_bill_is_paid_once_ever(ledger):
    ledger.add_bill(_bill("B-1", "INV-PR-20931"))
    p = Payment(id="PAY-1", bill_id="B-1", vendor_id="V-003", amount_pence=102_000, pay_on=date(2026, 12, 4),
                status="planned", idempotency_key="k1")
    ledger.add_payment(p)
    with pytest.raises(DuplicatePayment):
        ledger.add_payment(p.model_copy(update={"id": "PAY-2", "idempotency_key": "k2"}))


def test_freeze_vendor(ledger):
    v = ledger.freeze_vendor("V-002", "bank-detail change requested by email; awaiting call-back")
    assert v.status == "frozen" and ledger.vendor("V-002").status == "frozen"
