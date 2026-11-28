"""Deterministic checks on one incoming message.

The Reader (a model) only transcribes what is printed. Everything that decides
whether a bill is real, correct and payable is computed here, in code:
who really sent it, whether the numbers add up, whether the dates exist,
whether the bank details match the vendor master, whether we already have it,
and whether it matches what we ordered and received.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from schwifty import IBAN
from schwifty.exceptions import SchwiftyException

from ..models import Check, CheckStatus, InvoiceFacts, MessageFacts, Signal, Vendor
from ..money import MoneyError, parse_amount
from ..reader.parse import ParsedMessage
from ..services.ledger import Ledger, invoice_digits

PASS, FAIL, WARN, SKIP = CheckStatus.PASS, CheckStatus.FAIL, CheckStatus.WARN, CheckStatus.SKIP
VAT_ROUNDING_PENCE = 1  # a contract's gross price, split into net + 20% VAT and added back, can move by 1p

# ------------------------------------------------------------------ sender identity

_CONFUSABLE = str.maketrans({"0": "o", "1": "l", "3": "e", "5": "s", "7": "t", "@": "a", "$": "s",
                             "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "х": "x", "і": "i"})


def _skeleton(name: str) -> str:
    s = name.lower().translate(_CONFUSABLE).replace("rn", "m").replace("vv", "w")
    return re.sub(r"[^a-z]", "", s)


def _distance(a: str, b: str) -> int:
    """Damerau-Levenshtein (optimal string alignment)."""
    d = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i in range(len(a) + 1):
        d[i][0] = i
    for j in range(len(b) + 1):
        d[0][j] = j
    for i in range(1, len(a) + 1):
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            d[i][j] = min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                d[i][j] = min(d[i][j], d[i - 2][j - 2] + 1)
    return d[-1][-1]


def _name(domain: str) -> str:
    """'beanimport.test' -> 'beanimport'; 'mail.beanimport.co.uk' -> 'beanimport'."""
    labels = [l for l in domain.lower().split(".") if l]
    if len(labels) >= 3 and labels[-2] in ("co", "org", "ac", "gov", "com", "net"):
        return labels[-3]
    return labels[-2] if len(labels) >= 2 else (labels[0] if labels else "")


def lookalike_of(candidate: str, known: dict[str, str]) -> tuple[str, str] | None:
    """If `candidate` imitates a known domain, return (known_domain, how). Exact matches return None."""
    cand = candidate.lower()
    if cand in known:
        return None
    cn, cs = _name(cand), _skeleton(_name(cand))
    for k in known:
        kn, ks = _name(k), _skeleton(_name(k))
        if len(kn) < 5:
            continue
        if cs == ks:
            return k, "same letters with look-alike characters"
        if _distance(cn, kn) <= 2 and len(cn) >= 6:
            return k, f"{_distance(cn, kn)} character(s) away"
        if kn in cn or ks in cs:
            return k, "contains the real name plus extra words"
    return None


# ------------------------------------------------------------------ parsing helpers

_DATE_FORMATS = ("%d %b %Y", "%d %B %Y", "%Y-%m-%d", "%d/%m/%Y", "%d.%m.%Y", "%b %d, %Y", "%B %d, %Y",
                 "%d-%m-%Y", "%d %b, %Y")


def parse_date(text: str | None) -> tuple[date | None, str]:
    """Returns (date, problem). Impossible dates (31 Nov, month 13) are a problem, not a guess."""
    if not text:
        return None, "missing"
    t = " ".join(text.replace(",", ", ").split()).strip()
    t = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", t)
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(t, fmt).date(), ""
        except ValueError:
            continue
    shaped_like_a_date = (
        re.fullmatch(r"\d{4}-\d{1,2}-\d{1,2}", t) or re.fullmatch(r"\d{1,2}[/.-]\d{1,2}[/.-]\d{4}", t)
        or re.fullmatch(r"\d{1,2} (jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*,? \d{4}", t, re.I))
    if shaped_like_a_date:
        return None, f"impossible date {text!r}"
    return None, f"unreadable date {text!r}"


_DISCOUNT = re.compile(r"(\d+(?:\.\d+)?)\s*%[^.]*?within\s+(\d+)\s+days", re.I)


def parse_discount(terms: str | None, issued: date | None) -> tuple[int, date] | None:
    """'2% discount if paid within 10 days' -> (200 basis points, issue date + 10 days)."""
    if not terms or not issued:
        return None
    m = _DISCOUNT.search(terms)
    if not m:
        return None
    bp = int(round(float(m.group(1)) * 100))
    if not 0 < bp <= 1000:  # discounts over 10 % are not believable; ignore rather than chase them
        return None
    return bp, issued + timedelta(days=int(m.group(2)))


# ------------------------------------------------------------------ the report


@dataclass
class CheckReport:
    checks: list[Check] = field(default_factory=list)
    vendor_id: str | None = None  # a VERIFIED supplier: the sender's domain is on file for it
    claimed_vendor_id: str | None = None  # who the message claims to be from, when that isn't verified
    internal_sender: bool = False
    po_id: str | None = None
    contract_id: str | None = None
    total_pence: int | None = None  # printed total, parsed by code
    computed_total_pence: int | None = None  # what the lines actually add up to
    issued: date | None = None
    due: date | None = None
    discount: tuple[int, date] | None = None
    lookalike: bool = False
    impersonates_us: bool = False
    bank_changed: bool = False
    duplicate: bool = False
    probable_duplicate: bool = False
    arithmetic_ok: bool = False
    dates_ok: bool = False
    three_way_match: bool = False
    contract_match: bool = False
    tampered: bool = False

    def add(self, name: str, status: CheckStatus, detail: str = "", **data) -> Check:
        c = Check(name=name, status=status, detail=detail, data=data)
        self.checks.append(c)
        return c

    def failed(self) -> list[Check]:
        return [c for c in self.checks if c.status == FAIL]

    def to_json(self) -> dict:
        return {
            "vendor_id": self.vendor_id, "claimed_vendor_id": self.claimed_vendor_id,
            "internal_sender": self.internal_sender, "po_id": self.po_id, "contract_id": self.contract_id,
            "total_pence": self.total_pence, "computed_total_pence": self.computed_total_pence,
            "issued": self.issued, "due": self.due,
            "discount": {"bp": self.discount[0], "by": self.discount[1]} if self.discount else None,
            "flags": {k: getattr(self, k) for k in ("lookalike", "impersonates_us", "bank_changed", "duplicate",
                                                     "probable_duplicate", "arithmetic_ok", "dates_ok",
                                                     "three_way_match", "contract_match", "tampered")},
            "checks": [c.model_dump(mode="json") for c in self.checks],
        }


def _amount_or_none(text: str | None) -> int | None:
    try:
        return parse_amount(text) if text else None
    except MoneyError:
        return None


def _bank_check(r: "CheckReport", inv: InvoiceFacts, vendor: Vendor | None) -> None:
    claimed = (inv.bank_details.iban or "").replace(" ", "").upper() if inv.bank_details else ""
    if not claimed:
        r.add("bank_details", PASS, "no bank details printed; we only ever pay the account on file")
        return
    try:
        IBAN(claimed)
        valid = True
    except SchwiftyException:
        valid = False
    on_file = vendor.bank.iban if vendor else None
    if on_file and claimed == on_file:
        r.add("bank_details", PASS, "printed account matches the vendor master")
    elif on_file:
        r.bank_changed = True
        r.add("bank_details", FAIL, "printed bank account DIFFERS from the vendor master (payment redirection risk)",
              claimed_valid_iban=valid)
    else:
        r.bank_changed = True
        r.add("bank_details", FAIL, "asks to be paid to an account that is not on file", claimed_valid_iban=valid)


def _vendor_by_name(ledger: Ledger, name: str | None) -> Vendor | None:
    if not name:
        return None
    key = _skeleton(name)
    for v in ledger.vendors():
        if _skeleton(v.name) == key or (len(key) >= 6 and (key in _skeleton(v.name) or _skeleton(v.name) in key)):
            return v
    return None


def run_checks(parsed: ParsedMessage, facts: MessageFacts | None, ledger: Ledger, today: date) -> CheckReport:
    r = CheckReport()
    known = ledger.known_domains()
    own = ledger.rules.ap_mailbox.split("@", 1)[1].lower()

    # --- who sent it ------------------------------------------------------------------------
    inv_claim: InvoiceFacts | None = facts.invoice if facts else None
    vendors = ledger.vendors_for_domain(parsed.from_domain)
    if vendors:
        r.vendor_id = vendors[0].id
        r.add("sender", PASS, f"{parsed.from_domain} belongs to {vendors[0].name}", vendor_id=vendors[0].id)
    elif parsed.from_domain == own:
        if parsed.auth.get("dmarc") == "pass":
            r.internal_sender = True
            r.add("sender", PASS, "internal sender (our own domain, DMARC pass)")
        else:
            r.impersonates_us = True
            r.add("sender", FAIL, "claims to be from our own domain but fails email authentication")
    else:
        own_look = lookalike_of(parsed.from_domain, {own: "self"})
        hit = lookalike_of(parsed.from_domain, known)
        if own_look:
            r.impersonates_us = True
            r.add("sender", FAIL, f"{parsed.from_domain} imitates our own domain {own} ({own_look[1]})")
        elif hit:
            r.lookalike = True
            r.claimed_vendor_id = known[hit[0]]
            r.add("sender", FAIL, f"{parsed.from_domain} imitates {hit[0]} ({hit[1]}); not a domain on file",
                  imitates=hit[0], imitates_vendor=known[hit[0]])
        else:
            named = _vendor_by_name(ledger, inv_claim.vendor_name if inv_claim else None)
            if named:
                r.claimed_vendor_id = named.id
                r.add("sender", FAIL, f"claims to be {named.name}, but {parsed.from_domain} is not their domain on file")
            else:
                r.add("sender", WARN, f"{parsed.from_domain or 'unknown sender'} is not a supplier on file")

    if parsed.reply_to_domain and parsed.reply_to_domain != parsed.from_domain:
        r.add("reply_to", FAIL, f"replies would go to {parsed.reply_to_domain}, not {parsed.from_domain}")
    else:
        r.add("reply_to", PASS)

    bad_auth = [k for k, v in parsed.auth.items() if v and v != "pass"]
    if not any(parsed.auth.values()):
        r.add("email_auth", WARN, "no SPF/DKIM/DMARC results on this message")
    elif bad_auth:
        r.add("email_auth", WARN, f"failed or missing: {', '.join(bad_auth)}")
    else:
        r.add("email_auth", PASS, "SPF, DKIM and DMARC pass (note: a lookalike domain can pass for itself)")

    r.tampered = parsed.tampered
    if parsed.tampered:
        kinds = sorted({h.kind for h in parsed.hidden})
        r.add("hidden_content", FAIL, f"text hidden from a human reader ({', '.join(kinds)})",
              spans=[h.to_json() for h in parsed.hidden[:10]])
    else:
        r.add("hidden_content", PASS)

    if facts:
        for s in facts.signals:
            r.add(f"signal:{s.value}", WARN, "reported by the Reader (advisory; it read untrusted text)")

    inv: InvoiceFacts | None = facts.invoice if facts else None
    if not inv:
        asked = _amount_or_none(facts.amount_requested) if facts else None
        if asked:
            r.total_pence = asked
            r.add("money_request", WARN, f"asks for {asked / 100:,.2f} with no invoice to check it against")
        r.add("invoice", SKIP, "no invoice in this message")
        return r

    # Run the bill checks against the verified supplier, or against the one the message CLAIMS to be from,
    # so the trace shows exactly which checks a copied invoice passes and which ones it fails.
    vid = r.vendor_id or r.claimed_vendor_id
    vendor: Vendor | None = ledger.vendor(vid) if vid else None
    if vendor and vendor.status == "frozen":
        r.add("vendor_status", FAIL, f"{vendor.name} is frozen: {vendor.frozen_reason}")

    # --- do the numbers add up ---------------------------------------------------------------
    if not inv.lines and not inv.invoice_number:
        # A bare payment request (no invoice at all): there is nothing to add up. It can't pass P8 either.
        r.total_pence = _amount_or_none(inv.total)
        r.add("arithmetic", SKIP, "no invoice: a bare request for money, nothing to add up")
        r.add("dates", SKIP, "no invoice dates")
        _bank_check(r, inv, vendor)
        if vendor:
            _match(r, inv, vendor, ledger)
        return r
    try:
        line_sum = sum(parse_amount(l.amount) for l in inv.lines if l.amount)
        sub = parse_amount(inv.subtotal) if inv.subtotal else line_sum
        vat = parse_amount(inv.vat) if inv.vat else 0
        total = parse_amount(inv.total) if inv.total else None
        r.total_pence, r.computed_total_pence = total, line_sum + vat
        problems = []
        if inv.lines and line_sum != sub:
            problems.append(f"lines add up to {line_sum / 100:,.2f} but subtotal says {sub / 100:,.2f}")
        if total is not None and sub + vat != total:
            problems.append(f"subtotal + VAT = {(sub + vat) / 100:,.2f} but total says {total / 100:,.2f}")
        if total is None:
            problems.append("no total printed")
        r.arithmetic_ok = not problems
        r.add("arithmetic", PASS if not problems else FAIL, "; ".join(problems) or "lines, subtotal, VAT and total agree")
        if not problems:
            r.computed_total_pence = total
    except MoneyError as e:
        r.add("arithmetic", FAIL, f"an amount can't be read without guessing: {e}")

    # --- do the dates exist ------------------------------------------------------------------
    r.issued, p1 = parse_date(inv.invoice_date)
    r.due, p2 = parse_date(inv.due_date)
    date_problems = []
    if p1 and p1 != "missing":
        date_problems.append(f"invoice date: {p1}")
    if p2:
        date_problems.append(f"due date: {p2}")
    if r.issued and r.due and r.due < r.issued:
        date_problems.append("due date is before the invoice date")
    if r.issued and r.issued > today + timedelta(days=1):
        date_problems.append("invoice is dated in the future")
    if not r.due and r.issued and vendor:
        r.due = r.issued + timedelta(days=vendor.payment_terms_days)
        date_problems.append(f"no due date printed; using {vendor.payment_terms_days}-day terms on file")
    r.dates_ok = r.due is not None and not any("impossible" in p or "before" in p or "future" in p for p in date_problems)
    r.add("dates", PASS if not date_problems else (WARN if r.dates_ok else FAIL),
          "; ".join(date_problems) or "dates are valid", issued=str(r.issued), due=str(r.due))
    r.discount = parse_discount(inv.early_payment_terms, r.issued)

    # --- bank details -------------------------------------------------------------------------
    _bank_check(r, inv, vendor)

    # --- have we seen it before ---------------------------------------------------------------
    if vendor and inv.invoice_number:
        if ledger.find_bill(vendor.id, inv.invoice_number):
            r.duplicate = True
            r.add("duplicate", FAIL, f"invoice {inv.invoice_number} from {vendor.name} is already in the books")
        else:
            digits = invoice_digits(inv.invoice_number)
            twins = [b for b in ledger.bills(vendor.id)
                     if digits and invoice_digits(b.invoice_number) == digits
                     or (r.total_pence and b.total_pence == r.total_pence and b.invoice_date == r.issued)]
            if twins:
                r.probable_duplicate = True
                r.add("duplicate", WARN, f"looks like {twins[0].invoice_number} already in the books")
            else:
                r.add("duplicate", PASS)

    # --- does it match what we ordered and received --------------------------------------------
    if vendor:
        _match(r, inv, vendor, ledger)
    return r


def _match(r: CheckReport, inv: InvoiceFacts, vendor: Vendor, ledger: Ledger) -> None:
    tol = ledger.rules.match_tolerance_bp
    amount = r.computed_total_pence if r.arithmetic_ok else None
    po = None
    ref = (inv.po_reference or "").upper().replace(" ", "")
    if ref:
        po = ledger.purchase_order(ref) or ledger.purchase_order(ref if ref.startswith("PO-") else f"PO-{ref}")
    if po and po.vendor_id != vendor.id:
        r.add("three_way_match", FAIL, f"{po.id} belongs to another supplier")
        return
    if po:
        r.po_id = po.id
        received: dict[str, int] = {}
        for g in ledger.receipts_for(po.id):
            for ln in g.lines:
                received[ln.sku] = received.get(ln.sku, 0) + ln.qty
        recv_value = 0
        for l in po.lines:
            net = min(received.get(l.sku, 0), l.qty) * l.unit_price_pence
            recv_value += net + (net * l.vat_rate_pct + 50) // 100
        if amount is None:
            r.add("three_way_match", FAIL, "can't match: the invoice amounts don't add up")
            return
        remaining = ledger.po_remaining_pence(po.id).value  # order value not yet billed
        already_billed = po.gross_pence - remaining
        ceiling = min(remaining, recv_value - already_billed)
        ok = 0 < amount <= ceiling * (10_000 + tol) // 10_000
        r.three_way_match = ok
        r.add("three_way_match", PASS if ok else FAIL,
              f"invoice {amount / 100:,.2f}; ordered {po.gross_pence / 100:,.2f}; received "
              f"{recv_value / 100:,.2f}; already billed {already_billed / 100:,.2f}; may bill at most "
              f"{max(ceiling, 0) / 100:,.2f} (+{tol / 100:.2f}% tolerance)", po_id=po.id)
        return
    contracts = ledger.contracts_for(vendor.id)
    if contracts and amount is not None:
        c = contracts[0]
        # VAT rounding: a gross price split into net + VAT and added back can land a penny either side
        ok = c.expected_min_pence - VAT_ROUNDING_PENCE <= amount <= c.expected_max_pence + VAT_ROUNDING_PENCE
        r.contract_id, r.contract_match = c.id, ok
        r.add("contract_match", PASS if ok else FAIL,
              f"{amount / 100:,.2f} vs expected {c.expected_min_pence / 100:,.2f}-{c.expected_max_pence / 100:,.2f} "
              f"for {c.description}", contract_id=c.id)
        return
    r.add("three_way_match", FAIL, "no purchase order or contract on file for this bill")
