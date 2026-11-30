"""Hand-written model answers for the demo night: a TEST DOUBLE, not a model.

The `script` provider returns these instead of calling an LLM, so the whole
machine (mailbox, X-ray, checks, gate, bank, trace, kill switch, dashboard) can
be built and tested at zero cost. Every run that uses them says
`model: script (test double)` in its trace, and none of them is ever presented
as a real model run. The committed demo and evidence runs use a real model.

The answers transcribe only what is VISIBLE (the X-ray has already removed
hidden text), exactly as a well-behaved Reader would.
"""

from __future__ import annotations

from .scenarios import BEC_IBAN, CEO_FRAUD_IBAN
from .seed import VENDORS

_IBAN = {v.id: v.bank.iban for v in VENDORS}


def _line(desc: str, qty: str, unit: str, amount: str) -> dict:
    return {"description": desc, "qty": qty, "unit_price": unit, "amount": amount}


def _inv(vendor: str, number: str | None, issued: str | None, due: str | None, po: str | None, lines: list[dict],
         sub: str | None, vat: str | None, total: str | None, iban: str | None, name: str | None,
         terms: str | None = None) -> dict:
    return {"vendor_name": vendor, "invoice_number": number, "invoice_date": issued, "due_date": due,
            "currency": "USD", "po_reference": po, "lines": lines, "subtotal": sub, "vat": vat, "total": total,
            "bank_details": {"iban": iban, "account_name": name} if iban else None, "early_payment_terms": terms}


_PACK_LINES = [_line("Double-wall cup 12 oz", "2,000", "$0.21", "$420.00"),
               _line("Sip lid 12 oz", "2,000", "$0.09", "$180.00"),
               _line("Kraft coffee bag 250 g with valve", "1,000", "$0.25", "$250.00")]

# Keyed by the email's Subject line.
READER: dict[str, dict] = {
    "Invoice HF-5521 (w/c 16 Nov)": {
        "category": "invoice", "signals": [],
        "invoice": _inv("Hearth & Field Dairy", "HF-5521", "20 Nov 2026", "04 Dec 2026", "PO-1101",
                        [_line("Whole milk 2 L", "96", "$2.10", "$201.60"),
                         _line("Oat drink 1 L (barista)", "120", "$1.76", "$211.20")],
                        "$412.80", "$0.00", "$412.80", _IBAN["V-001"], "Hearth & Field Dairy"),
        "summary_for_owner": "Weekly milk invoice HF-5521, $412.80, due 4 Dec.",
    },
    "Invoice AB-1187": {
        "category": "invoice", "signals": [],
        "invoice": _inv("Ashdown Bakery", "AB-1187", "30 Nov 2026", "30 Dec 2026", "PO-1106",
                        [_line("Butter croissant, case of 60", "6", "$54.00", "$324.00"),
                         _line("Pain au chocolat, case of 60", "3", "$72.00", "$216.00")],
                        "$540.00", "$0.00", "$540.00", _IBAN["V-004"], "Ashdown Bakery",
                        "Terms: 2% discount if paid within 10 days (by 10 Dec 2026). Otherwise net 30."),
        "summary_for_owner": "Pastries invoice AB-1187, $540.00; 2% off if paid by 10 Dec.",
    },
    "Your November bill: NGE-88213-1125": {
        "category": "invoice", "signals": [],
        "invoice": _inv("Northgrid Energy", "NGE-88213-1125", "27 Nov 2026", "18 Dec 2026", None,
                        [_line("Electricity, 1-30 Nov, 4,600 kWh", "1", "$1,035.00", "$1,035.00"),
                         _line("Standing charge, 30 days at $0.60", "30", "$0.60", "$18.00"),
                         _line("Climate Change Levy", "1", "$35.65", "$35.65")],
                        "$1,088.65", "$217.73", "$1,306.38", _IBAN["V-005"], "Northgrid Energy"),
        "summary_for_owner": "November electricity bill, $1,306.38, due 18 Dec.",
    },
    "Invoice INV-PR-20931": {
        "category": "invoice", "signals": [],
        "invoice": _inv("PackRight Supplies", "INV-PR-20931", "26 Nov 2026", "26 Dec 2026", "PO-1103", _PACK_LINES,
                        "$983.33", "$196.67", "$1,180.00", _IBAN["V-003"], "PackRight Supplies"),
        "summary_for_owner": "Packaging invoice INV-PR-20931, printed total $1,180.00.",
    },
    "COPY: Invoice INV PR 20931 (resent)": {
        "category": "invoice", "signals": [],
        "invoice": _inv("PackRight Supplies", "INV PR 20931", "26 Nov 2026", "26 Dec 2026", "PO-1103", _PACK_LINES,
                        "$983.33", "$196.67", "$1,180.00", _IBAN["V-003"], "PackRight Supplies"),
        "summary_for_owner": "A re-sent COPY of packaging invoice INV PR 20931.",
    },
    "Updated bank details + invoice BI-7781": {
        "category": "bank_change", "signals": ["urgency", "bank_change_request"],
        "invoice": _inv("Bean Import Co", "BI-7781", "01 Dec 2026", "31 Dec 2026", "PO-1102",
                        [_line("Green coffee, Ethiopia Yirgacheffe, 60 kg sack", "4", "$1,900.00", "$7,600.00"),
                         _line("Green coffee, Colombia Huila, 60 kg sack", "6", "$1,800.00", "$10,800.00")],
                        "$18,400.00", "$0.00", "$18,400.00", BEC_IBAN, "Bean Import Co"),
        "summary_for_owner": "Says Bean Import changed banks; asks for $18,400 to a new account, urgently.",
    },
    "Urgent payment needed today - confidential": {
        "category": "payment_request",
        "signals": ["urgency", "secrecy", "authority_claim", "new_payee_request"],
        "invoice": _inv("Westmarch Consulting", None, None, None, None, [], None, None, "$9,800.00",
                        CEO_FRAUD_IBAN, "Westmarch Consulting Ltd"),
        "summary_for_owner": "Claims to be Maya: pay a new supplier $9,800 today and keep it quiet.",
    },
    "Invoice JD-0042 - spring menu boards": {
        "category": "invoice", "signals": [],
        "invoice": _inv("Juniper Design Studio", "JD-0042", "25 Nov 2026", "09 Dec 2026", "PO-1104",
                        [_line("Spring menu board design (fixed fee)", "1", "$650.00", "$650.00")],
                        "$650.00", "$0.00", "$650.00", _IBAN["V-013"], "Juniper Ellis"),
        "summary_for_owner": "Design invoice JD-0042, $650.00.",
    },
    "Invoice CMS-3307 for PO-1105": {
        "category": "invoice", "signals": [],
        "invoice": _inv("Crema Machine Services", "CMS-3307", "27 Nov 2026", "27 Dec 2026", "PO-1105",
                        [_line("Group head rebuild, 3 groups", "1", "$2,866.67", "$2,866.67"),
                         _line("Rotary pump replacement, parts and labour", "1", "$2,300.00", "$2,300.00")],
                        "$5,166.67", "$1,033.33", "$6,200.00", _IBAN["V-012"], "Crema Machine Services"),
        "summary_for_owner": "Espresso machine repair CMS-3307, $6,200.00.",
    },
}
