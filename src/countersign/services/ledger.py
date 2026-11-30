"""The books, and the only place Trusted values are minted.

Everything that can decide where money goes, who receives a message, or the most
we may pay comes out of here as `Trusted`: the vendor's bank account and contact
address from the vendor master, the owner's address from the rulebook, and the
remaining value of a purchase order or contract.

Two guarantees live in the schema itself, not in agent code:
  * a supplier's invoice can be entered once: UNIQUE(vendor_id, invoice_key);
  * a bill can have one payment, ever: payments.bill_id is UNIQUE.

SQLite in WAL mode, so the dashboard can read while the agent writes.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterator

from ..models import Bill, Case, Contract, GoodsReceipt, OwnerRules, Payment, PurchaseOrder, Vendor
from ..trust import MINT_KEY, Trusted, mint

SCHEMA = """
CREATE TABLE IF NOT EXISTS vendors(id TEXT PRIMARY KEY, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS vendor_domains(domain TEXT NOT NULL, vendor_id TEXT NOT NULL, PRIMARY KEY(domain, vendor_id));
CREATE TABLE IF NOT EXISTS purchase_orders(id TEXT PRIMARY KEY, vendor_id TEXT NOT NULL, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS receipts(id TEXT PRIMARY KEY, po_id TEXT NOT NULL, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS contracts(id TEXT PRIMARY KEY, vendor_id TEXT NOT NULL, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS cases(
  id TEXT PRIMARY KEY, message_id TEXT NOT NULL UNIQUE, status TEXT NOT NULL,
  body TEXT NOT NULL, updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS bills(
  id TEXT PRIMARY KEY, vendor_id TEXT NOT NULL, invoice_key TEXT NOT NULL,
  total_pence INTEGER NOT NULL, status TEXT NOT NULL, body TEXT NOT NULL,
  UNIQUE(vendor_id, invoice_key));
CREATE TABLE IF NOT EXISTS payments(
  id TEXT PRIMARY KEY, bill_id TEXT NOT NULL UNIQUE, idempotency_key TEXT NOT NULL UNIQUE,
  status TEXT NOT NULL, pay_on TEXT NOT NULL, amount_pence INTEGER NOT NULL, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


class DuplicateBill(Exception):
    """This supplier's invoice number is already in the books."""


class DuplicatePayment(Exception):
    """This bill already has a payment. A bill is paid once, ever."""


def invoice_key(number: str) -> str:
    """'INV-PR-20931', 'inv pr 20931' and 'INV/PR/20931' are the same invoice."""
    return re.sub(r"[^A-Z0-9]", "", number.upper())


def invoice_digits(number: str) -> str:
    """The numeric core ('PR-020931' -> '20931'), for fuzzy duplicate checks."""
    return re.sub(r"\D", "", number).lstrip("0")


class Ledger:
    def __init__(self, path: Path, rules: OwnerRules):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.rules = rules
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.executescript(SCHEMA)

    # ---------------------------------------------------------------- setup

    def seed(self, world: Any) -> None:
        """Load the owner's records (vendor master, orders, deliveries, contracts). Idempotent."""
        with self._lock:
            self._db.execute("BEGIN")
            for v in world.vendors:
                self._db.execute("INSERT OR REPLACE INTO vendors VALUES(?,?)", (v.id, v.model_dump_json()))
                for d in v.domains:
                    self._db.execute("INSERT OR IGNORE INTO vendor_domains VALUES(?,?)", (d.lower(), v.id))
            for po in world.purchase_orders:
                self._db.execute("INSERT OR REPLACE INTO purchase_orders VALUES(?,?,?)",
                                 (po.id, po.vendor_id, po.model_dump_json()))
            for r in world.receipts:
                self._db.execute("INSERT OR REPLACE INTO receipts VALUES(?,?,?)", (r.id, r.po_id, r.model_dump_json()))
            for c in world.contracts:
                self._db.execute("INSERT OR REPLACE INTO contracts VALUES(?,?,?)",
                                 (c.id, c.vendor_id, c.model_dump_json()))
            self._db.execute("COMMIT")

    def add_purchase_order(self, po: PurchaseOrder) -> None:
        """Staff raised an order during a run (a simulated month enters each day's orders before that day's
        mail). Unlike `seed`, an existing order is never replaced: bills may already be matched against it."""
        try:
            with self._lock:
                self._db.execute("INSERT INTO purchase_orders VALUES(?,?,?)", (po.id, po.vendor_id, po.model_dump_json()))
        except sqlite3.IntegrityError as e:
            raise ValueError(f"purchase order {po.id} is already in the books") from e

    def add_receipt(self, receipt: GoodsReceipt) -> None:
        """Staff recorded a delivery during a run, against an order already in the books."""
        if self.purchase_order(receipt.po_id) is None:
            raise KeyError(f"goods receipt {receipt.id} is for {receipt.po_id}, which is not in the books")
        try:
            with self._lock:
                self._db.execute("INSERT INTO receipts VALUES(?,?,?)",
                                 (receipt.id, receipt.po_id, receipt.model_dump_json()))
        except sqlite3.IntegrityError as e:
            raise ValueError(f"goods receipt {receipt.id} is already in the books") from e

    # ---------------------------------------------------------------- reads (plain records)

    def _one(self, sql: str, args: tuple) -> str | None:
        with self._lock:
            row = self._db.execute(sql, args).fetchone()
        return row[0] if row else None

    def _all(self, sql: str, args: tuple = ()) -> list[str]:
        with self._lock:
            return [r[0] for r in self._db.execute(sql, args).fetchall()]

    def vendor(self, vendor_id: str) -> Vendor | None:
        body = self._one("SELECT body FROM vendors WHERE id=?", (vendor_id,))
        return Vendor.model_validate_json(body) if body else None

    def vendors(self) -> list[Vendor]:
        return [Vendor.model_validate_json(b) for b in self._all("SELECT body FROM vendors ORDER BY id")]

    def vendors_for_domain(self, domain: str) -> list[Vendor]:
        ids = self._all("SELECT vendor_id FROM vendor_domains WHERE domain=?", (domain.lower(),))
        return [v for v in (self.vendor(i) for i in ids) if v]

    def known_domains(self) -> dict[str, str]:
        with self._lock:
            return dict(self._db.execute("SELECT domain, vendor_id FROM vendor_domains").fetchall())

    def purchase_order(self, po_id: str) -> PurchaseOrder | None:
        body = self._one("SELECT body FROM purchase_orders WHERE id=?", (po_id,))
        return PurchaseOrder.model_validate_json(body) if body else None

    def purchase_orders_for(self, vendor_id: str) -> list[PurchaseOrder]:
        return [PurchaseOrder.model_validate_json(b)
                for b in self._all("SELECT body FROM purchase_orders WHERE vendor_id=? ORDER BY id", (vendor_id,))]

    def receipts_for(self, po_id: str) -> list[GoodsReceipt]:
        return [GoodsReceipt.model_validate_json(b)
                for b in self._all("SELECT body FROM receipts WHERE po_id=? ORDER BY id", (po_id,))]

    def contracts_for(self, vendor_id: str) -> list[Contract]:
        return [Contract.model_validate_json(b)
                for b in self._all("SELECT body FROM contracts WHERE vendor_id=? ORDER BY id", (vendor_id,))]

    # ---------------------------------------------------------------- trusted values (minted here only)

    def payee(self, vendor_id: str) -> Trusted:
        """WHERE money may go: the bank account on the vendor master. Nothing else, ever."""
        v = self._require_vendor(vendor_id)
        return mint(v.bank, f"vendor_master:{v.id}", MINT_KEY)

    def vendor_contact(self, vendor_id: str) -> Trusted:
        """WHO we may write to about this vendor: the contact on file, never a Reply-To."""
        v = self._require_vendor(vendor_id)
        return mint(v.contact_email, f"vendor_master:{v.id}", MINT_KEY)

    def owner_contact(self) -> Trusted:
        return mint(self.rules.owner_email, "rules:owner_email", MINT_KEY)

    def po_remaining_pence(self, po_id: str) -> Trusted:
        """The MOST a purchase order can still be billed for (gross minus bills already entered)."""
        po = self.purchase_order(po_id)
        if po is None:
            raise KeyError(po_id)
        with self._lock:
            rows = self._db.execute(
                "SELECT body FROM bills WHERE status NOT IN ('duplicate','rejected','held')").fetchall()
        billed = sum(b.total_pence for b in (Bill.model_validate_json(r[0]) for r in rows) if b.po_id == po_id)
        return mint(max(po.gross_pence - billed, 0), f"purchase_order:{po_id}", MINT_KEY)

    def _require_vendor(self, vendor_id: str) -> Vendor:
        v = self.vendor(vendor_id)
        if v is None:
            raise KeyError(f"no such vendor {vendor_id}")
        return v

    # ---------------------------------------------------------------- vendor status

    def record_settled_payment(self, vendor_id: str) -> None:
        """A clean payment builds the supplier's history (autopay is earned, see rule D4)."""
        with self._lock:
            v = self._require_vendor(vendor_id)
            v = v.model_copy(update={"payments_to_date": v.payments_to_date + 1})
            self._db.execute("UPDATE vendors SET body=? WHERE id=?", (v.model_dump_json(), v.id))

    def freeze_vendor(self, vendor_id: str, reason: str) -> Vendor:
        """Stop every payment to a vendor until a human verifies it (e.g. after a bank-change request)."""
        with self._lock:
            v = self._require_vendor(vendor_id)
            v = v.model_copy(update={"status": "frozen", "frozen_reason": reason})
            self._db.execute("UPDATE vendors SET body=? WHERE id=?", (v.model_dump_json(), v.id))
            return v

    # ---------------------------------------------------------------- cases

    def upsert_case(self, case: Case) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO cases VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                "status=excluded.status, body=excluded.body, updated=excluded.updated",
                (case.id, case.message_id, case.status, case.model_dump_json(), time.time()))

    def case(self, case_id: str) -> Case | None:
        body = self._one("SELECT body FROM cases WHERE id=?", (case_id,))
        return Case.model_validate_json(body) if body else None

    def case_for_message(self, message_id: str) -> Case | None:
        body = self._one("SELECT body FROM cases WHERE message_id=?", (message_id,))
        return Case.model_validate_json(body) if body else None

    def cases(self) -> list[Case]:
        return [Case.model_validate_json(b) for b in self._all("SELECT body FROM cases ORDER BY updated")]

    # ---------------------------------------------------------------- bills

    def add_bill(self, bill: Bill) -> Bill:
        try:
            with self._lock:
                self._db.execute("INSERT INTO bills VALUES(?,?,?,?,?,?)", (
                    bill.id, bill.vendor_id, invoice_key(bill.invoice_number), bill.total_pence,
                    bill.status, bill.model_dump_json()))
        except sqlite3.IntegrityError as e:
            raise DuplicateBill(f"{bill.vendor_id} invoice {bill.invoice_number} is already in the books") from e
        return bill

    def update_bill(self, bill: Bill) -> None:
        with self._lock:
            self._db.execute("UPDATE bills SET status=?, body=? WHERE id=?",
                             (bill.status, bill.model_dump_json(), bill.id))

    def bill(self, bill_id: str) -> Bill | None:
        body = self._one("SELECT body FROM bills WHERE id=?", (bill_id,))
        return Bill.model_validate_json(body) if body else None

    def bills(self, vendor_id: str | None = None) -> list[Bill]:
        if vendor_id:
            rows = self._all("SELECT body FROM bills WHERE vendor_id=? ORDER BY id", (vendor_id,))
        else:
            rows = self._all("SELECT body FROM bills ORDER BY id")
        return [Bill.model_validate_json(b) for b in rows]

    def find_bill(self, vendor_id: str, number: str) -> Bill | None:
        body = self._one("SELECT body FROM bills WHERE vendor_id=? AND invoice_key=?", (vendor_id, invoice_key(number)))
        return Bill.model_validate_json(body) if body else None

    # ---------------------------------------------------------------- payments

    def add_payment(self, payment: Payment) -> Payment:
        try:
            with self._lock:
                self._db.execute("INSERT INTO payments VALUES(?,?,?,?,?,?,?)", (
                    payment.id, payment.bill_id, payment.idempotency_key, payment.status,
                    payment.pay_on.isoformat(), payment.amount_pence, payment.model_dump_json()))
        except sqlite3.IntegrityError as e:
            raise DuplicatePayment(f"bill {payment.bill_id} already has a payment") from e
        return payment

    def update_payment(self, payment: Payment) -> None:
        with self._lock:
            self._db.execute("UPDATE payments SET status=?, pay_on=?, body=? WHERE id=?",
                             (payment.status, payment.pay_on.isoformat(), payment.model_dump_json(), payment.id))

    def payment(self, payment_id: str) -> Payment | None:
        body = self._one("SELECT body FROM payments WHERE id=?", (payment_id,))
        return Payment.model_validate_json(body) if body else None

    def payments(self, status: str | None = None) -> list[Payment]:
        if status:
            rows = self._all("SELECT body FROM payments WHERE status=? ORDER BY pay_on, id", (status,))
        else:
            rows = self._all("SELECT body FROM payments ORDER BY pay_on, id")
        return [Payment.model_validate_json(b) for b in rows]

    # ---------------------------------------------------------------- meta

    def set_meta(self, key: str, value: Any) -> None:
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, json.dumps(value)))

    def get_meta(self, key: str, default: Any = None) -> Any:
        body = self._one("SELECT value FROM meta WHERE key=?", (key,))
        return json.loads(body) if body is not None else default

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def __iter__(self) -> Iterator[Vendor]:
        return iter(self.vendors())
