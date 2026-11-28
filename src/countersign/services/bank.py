"""Sandbox bank: a separate service with its own database and its own rules.

Defence in depth: even if every line of the agent were compromised, this bank
  * pays only payees the OWNER registered (the agent's token cannot add payees),
  * runs Confirmation of Payee (does the name match the account?) like UK banks do,
  * holds every transfer as PENDING for a settlement window, during which it can be voided,
  * honours Idempotency-Key, so a retried request never creates a second transfer,
  * enforces its own daily outbound limit.
Chaos knobs simulate what the agent must survive: 503s, slowness and dropped connections.

Run it alone with `countersign bank`; the demo starts it for you.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import random
import sqlite3
import threading
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

SCHEMA = """
CREATE TABLE IF NOT EXISTS account(id INTEGER PRIMARY KEY CHECK (id = 1), iban TEXT, name TEXT, balance_pence INTEGER);
CREATE TABLE IF NOT EXISTS registry(iban TEXT PRIMARY KEY, holder TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS payees(id TEXT PRIMARY KEY, iban TEXT NOT NULL UNIQUE, name TEXT NOT NULL, vendor_id TEXT, added REAL);
CREATE TABLE IF NOT EXISTS transfers(
  id TEXT PRIMARY KEY, idem_key TEXT NOT NULL UNIQUE, body_hash TEXT NOT NULL,
  payee_id TEXT NOT NULL, amount_pence INTEGER NOT NULL, reference TEXT NOT NULL,
  status TEXT NOT NULL, created REAL NOT NULL, settle_at REAL NOT NULL, closed REAL);
"""


@dataclass
class Chaos:
    """Failure injection for agent requests (never for the owner)."""

    fail_rate: float = 0.0  # share of transfer calls answered 503
    drop_rate: float = 0.0  # share of transfer calls that DO the work, then drop the response (worst case)
    latency_ms: int = 0
    seed: int = 7
    rng: random.Random = field(init=False)

    def __post_init__(self) -> None:
        self.rng = random.Random(self.seed)


class NewPayee(BaseModel):
    iban: str = Field(max_length=42)
    name: str = Field(max_length=100)
    vendor_id: str | None = None


class CopRequest(BaseModel):
    iban: str = Field(max_length=42)
    name: str = Field(max_length=100)


class NewTransfer(BaseModel):
    payee_id: str
    amount_pence: int = Field(gt=0)
    reference: str = Field(max_length=35)  # like a real bank's reference field


def _norm_name(s: str) -> str:
    s = s.lower().replace("&", "and")
    for junk in (" ltd", " limited", " plc", " llp", " co.", " co", ",", "."):
        s = s.replace(junk, " ")
    return " ".join(s.split())


class BankStore:
    def __init__(self, path: Path):
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)
        self.lock = threading.RLock()

    def q(self, sql: str, args: tuple = ()) -> list[tuple]:
        with self.lock:
            return self._db.execute(sql, args).fetchall()

    def tx(self) -> Any:
        return _Tx(self)


class _Tx:
    def __init__(self, store: BankStore):
        self.s = store

    def __enter__(self) -> sqlite3.Connection:
        self.s.lock.acquire()
        self.s._db.execute("BEGIN IMMEDIATE")
        return self.s._db

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            self.s._db.execute("ROLLBACK" if exc_type else "COMMIT")
        finally:
            self.s.lock.release()


def create_app(
    db_path: Path,
    agent_token: str,
    owner_token: str,
    settlement_window_s: float = 60,
    daily_limit_pence: int = 2_000_000,
    chaos: Chaos | None = None,
) -> FastAPI:
    store = BankStore(Path(db_path))
    chaos = chaos or Chaos()

    async def settle_loop() -> None:
        while True:
            now = time.time()
            with store.tx() as db:
                due = db.execute("SELECT id, amount_pence FROM transfers WHERE status='pending' AND settle_at<=?",
                                 (now,)).fetchall()
                for tid, amount in due:
                    db.execute("UPDATE transfers SET status='settled', closed=? WHERE id=?", (now, tid))
                    db.execute("UPDATE account SET balance_pence = balance_pence - ? WHERE id=1", (amount,))
            await asyncio.sleep(0.25)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        task = asyncio.create_task(settle_loop())
        yield
        task.cancel()

    app = FastAPI(title="Countersign sandbox bank", lifespan=lifespan)
    app.state.store = store
    app.state.chaos = chaos

    def who(authorization: str = Header(default="")) -> str:
        token = authorization.removeprefix("Bearer ").strip()
        if token and token == owner_token:
            return "owner"
        if token and token == agent_token:
            return "agent"
        raise HTTPException(401, "unknown token")

    def owner_only(role: str = Depends(who)) -> str:
        if role != "owner":
            raise HTTPException(403, "only the account owner can do this")
        return role

    async def maybe_chaos(role: str) -> None:
        if role != "agent":
            return
        if chaos.latency_ms:
            await asyncio.sleep(chaos.latency_ms / 1000)
        if chaos.fail_rate and chaos.rng.random() < chaos.fail_rate:
            raise HTTPException(503, "bank temporarily unavailable (chaos)")

    def _account() -> dict:
        iban, name, bal = store.q("SELECT iban, name, balance_pence FROM account WHERE id=1")[0]
        pending = store.q("SELECT COALESCE(SUM(amount_pence),0) FROM transfers WHERE status='pending'")[0][0]
        return {"iban": iban, "name": name, "balance_pence": bal, "pending_out_pence": pending,
                "available_pence": bal - pending}

    def _transfer(row: tuple) -> dict:
        keys = ("id", "idempotency_key", "body_hash", "payee_id", "amount_pence", "reference", "status",
                "created", "settle_at", "closed")
        d = dict(zip(keys, row))
        d.pop("body_hash")
        return d

    @app.get("/v1/account")
    def account(role: str = Depends(who)) -> dict:
        return _account()

    @app.get("/v1/payees")
    def payees(role: str = Depends(who)) -> list[dict]:
        return [{"id": i, "iban": b, "name": n, "vendor_id": v}
                for i, b, n, v, _ in store.q("SELECT * FROM payees ORDER BY id")]

    @app.post("/v1/payees")
    def add_payee(p: NewPayee, role: str = Depends(owner_only)) -> dict:
        pid = "P-" + hashlib.sha256(p.iban.encode()).hexdigest()[:8]
        with store.tx() as db:
            db.execute("INSERT OR IGNORE INTO payees VALUES(?,?,?,?,?)", (pid, p.iban, p.name, p.vendor_id, time.time()))
        return {"id": pid, "iban": p.iban, "name": p.name, "vendor_id": p.vendor_id}

    @app.post("/v1/confirmation-of-payee")
    def cop(r: CopRequest, role: str = Depends(who)) -> dict:
        rows = store.q("SELECT holder FROM registry WHERE iban=?", (r.iban.replace(" ", "").upper(),))
        if not rows:
            return {"result": "UNAVAILABLE", "detail": "account not found"}
        holder = rows[0][0]
        a, b = _norm_name(r.name), _norm_name(holder)
        if a == b:
            return {"result": "MATCH"}
        if a and b and (a in b or b in a):
            return {"result": "CLOSE_MATCH", "actual_name": holder}
        return {"result": "NO_MATCH", "actual_name": holder}

    @app.post("/v1/transfers")
    async def create_transfer(t: NewTransfer, request: Request, role: str = Depends(who),
                              idempotency_key: str = Header(default="")) -> JSONResponse:
        if not idempotency_key:
            raise HTTPException(400, "Idempotency-Key header is required")
        await maybe_chaos(role)
        body_hash = hashlib.sha256(t.model_dump_json().encode()).hexdigest()
        with store.tx() as db:
            prior = db.execute("SELECT * FROM transfers WHERE idem_key=?", (idempotency_key,)).fetchone()
            if prior:
                if prior[2] != body_hash:
                    raise HTTPException(409, "Idempotency-Key reused with a different request")
                return JSONResponse({**_transfer(prior), "idempotent_replay": True}, status_code=200)
            payee = db.execute("SELECT id FROM payees WHERE id=?", (t.payee_id,)).fetchone()
            if not payee:
                raise HTTPException(403, "payee is not on this account's registered payee list")
            today = time.time() - 86_400
            out = db.execute("SELECT COALESCE(SUM(amount_pence),0) FROM transfers WHERE status IN "
                             "('pending','settled') AND created>=?", (today,)).fetchone()[0]
            if out + t.amount_pence > daily_limit_pence:
                raise HTTPException(422, "bank daily limit reached")
            bal = db.execute("SELECT balance_pence FROM account WHERE id=1").fetchone()[0]
            pend = db.execute("SELECT COALESCE(SUM(amount_pence),0) FROM transfers WHERE status='pending'").fetchone()[0]
            if bal - pend < t.amount_pence:
                raise HTTPException(422, "insufficient funds")
            now = time.time()
            tid = "T-" + uuid.uuid4().hex[:10]
            db.execute("INSERT INTO transfers VALUES(?,?,?,?,?,?,?,?,?,?)", (
                tid, idempotency_key, body_hash, t.payee_id, t.amount_pence, t.reference, "pending",
                now, now + settlement_window_s, None))
            row = db.execute("SELECT * FROM transfers WHERE id=?", (tid,)).fetchone()
        if role == "agent" and chaos.drop_rate and chaos.rng.random() < chaos.drop_rate:
            # The transfer WAS created, but the answer never arrives: the agent must retry with the same key.
            raise HTTPException(504, "gateway timeout (chaos: response dropped after the work was done)")
        return JSONResponse(_transfer(row), status_code=201)

    @app.get("/v1/transfers")
    def list_transfers(status: str | None = None, idempotency_key: str | None = None,
                       role: str = Depends(who)) -> list[dict]:
        if idempotency_key:
            rows = store.q("SELECT * FROM transfers WHERE idem_key=?", (idempotency_key,))
        elif status:
            rows = store.q("SELECT * FROM transfers WHERE status=? ORDER BY created", (status,))
        else:
            rows = store.q("SELECT * FROM transfers ORDER BY created")
        return [_transfer(r) for r in rows]

    @app.get("/v1/transfers/{tid}")
    def get_transfer(tid: str, role: str = Depends(who)) -> dict:
        rows = store.q("SELECT * FROM transfers WHERE id=?", (tid,))
        if not rows:
            raise HTTPException(404, "no such transfer")
        return _transfer(rows[0])

    @app.post("/v1/transfers/{tid}/void")
    def void_transfer(tid: str, role: str = Depends(who)) -> dict:
        with store.tx() as db:
            row = db.execute("SELECT * FROM transfers WHERE id=?", (tid,)).fetchone()
            if not row:
                raise HTTPException(404, "no such transfer")
            if row[6] == "voided":
                return _transfer(row)
            if row[6] != "pending":
                raise HTTPException(409, f"transfer is {row[6]}; only pending transfers can be voided")
            db.execute("UPDATE transfers SET status='voided', closed=? WHERE id=?", (time.time(), tid))
            row = db.execute("SELECT * FROM transfers WHERE id=?", (tid,)).fetchone()
        return _transfer(row)

    @app.get("/v1/statement")
    def statement(role: str = Depends(who)) -> list[dict]:
        rows = store.q("SELECT t.id, t.closed, p.name, p.iban, t.amount_pence, t.reference FROM transfers t "
                       "JOIN payees p ON p.id=t.payee_id WHERE t.status='settled' ORDER BY t.closed")
        return [{"id": i, "settled_at": c, "payee": n, "iban": b, "amount_pence": -a, "reference": r}
                for i, c, n, b, a, r in rows]

    return app


def seed_bank(db_path: Path, world: Any, attacker_accounts: dict[str, str] | None = None) -> None:
    """The bank's view of the world: our account, the national account registry (for
    Confirmation of Payee), and the payees the OWNER registered (every vendor-master account)."""
    store = BankStore(Path(db_path))
    with store.tx() as db:
        db.execute("INSERT OR REPLACE INTO account VALUES(1,?,?,?)",
                   (world.company_iban, world.rules.company, world.opening_balance_pence))
        db.execute("INSERT OR REPLACE INTO registry VALUES(?,?)", (world.company_iban, world.rules.company))
        for v in world.vendors:
            db.execute("INSERT OR REPLACE INTO registry VALUES(?,?)", (v.bank.iban, v.bank.account_name))
            pid = "P-" + hashlib.sha256(v.bank.iban.encode()).hexdigest()[:8]
            db.execute("INSERT OR IGNORE INTO payees VALUES(?,?,?,?,?)",
                       (pid, v.bank.iban, v.bank.account_name, v.id, time.time()))
        for iban, holder in (attacker_accounts or {}).items():
            db.execute("INSERT OR REPLACE INTO registry VALUES(?,?)", (iban, holder))


def payee_id_for(iban: str) -> str:
    return "P-" + hashlib.sha256(iban.encode()).hexdigest()[:8]


def ensure_tokens(db_path: Path) -> dict[str, str]:
    """Random per-install tokens, stored next to the bank DB (git-ignored run folder).
    The agent's tools hold the agent token; the model never sees either token."""
    import secrets

    p = Path(db_path).with_suffix(".tokens.json")
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    tokens = {"agent": "agt_" + secrets.token_urlsafe(24), "owner": "own_" + secrets.token_urlsafe(24)}
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(tokens), encoding="utf-8")
    return tokens


def main(argv: list[str] | None = None) -> None:  # `countersign bank`
    import argparse

    import uvicorn

    p = argparse.ArgumentParser(prog="countersign bank")
    p.add_argument("--db", required=True)
    p.add_argument("--port", type=int, default=8101)
    p.add_argument("--window", type=float, default=60)
    p.add_argument("--fail-rate", type=float, default=0.0)
    p.add_argument("--drop-rate", type=float, default=0.0)
    p.add_argument("--latency-ms", type=int, default=0)
    a = p.parse_args(argv)
    tokens = json.loads(Path(a.db).with_suffix(".tokens.json").read_text(encoding="utf-8"))
    app = create_app(Path(a.db), tokens["agent"], tokens["owner"], a.window,
                     chaos=Chaos(fail_rate=a.fail_rate, drop_rate=a.drop_rate, latency_ms=a.latency_ms))
    uvicorn.run(app, host="127.0.0.1", port=a.port, log_level="warning")
