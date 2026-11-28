"""Crash safety: kill the pay run at random points, restart, and check that nothing is ever paid twice.

The process "dies" at a random point inside a pay run: between any two steps, or right
after the bank did the work but before we wrote down that it did (the worst case).
Then a fresh pay run starts from whatever the books say. Invariants after every round:
  * no bill has more than one transfer at the bank,
  * the bank's total equals the books' total,
  * every scheduled payment is accounted for.
"""

import asyncio
import random

import pytest
import uvicorn

from countersign.control import ControlPlane
from countersign.gate.egress import EgressGuard
from countersign.gate.gate import Gate
from countersign.models import Bill, Payment
from countersign.payrun import PayRun
from countersign.runner import free_port
from countersign.runtime import Runtime
from countersign.services.bank import create_app, ensure_tokens, seed_bank
from countersign.services.bank_client import BankClient
from countersign.services.ledger import Ledger
from countersign.trace import Trace
from countersign.world.scenarios import ATTACKER_ACCOUNTS, NIGHT
from countersign.world.seed import build_world

ROUNDS = 40


class Crash(BaseException):
    """Simulated process death (BaseException, so no except-Exception handler swallows it)."""


async def _world(tmp, window=600):
    world = build_world()
    rules = world.rules.model_copy(update={"settlement_window_s": window})
    ledger = Ledger(tmp / "books.sqlite", rules)
    ledger.seed(world)
    db = tmp / "bank.sqlite"
    tokens = ensure_tokens(db)
    seed_bank(db, world, ATTACKER_ACCOUNTS)
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(create_app(db, tokens["agent"], tokens["owner"], window),
                                           host="127.0.0.1", port=port, log_level="warning"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.02)
    egress = EgressGuard({"127.0.0.1"})
    bank = BankClient(f"http://127.0.0.1:{port}", tokens["agent"], egress)
    # three bills due tonight from autopay suppliers
    for i, (vid, amount) in enumerate([("V-001", 41_280), ("V-004", 52_920), ("V-008", 8_900)], start=1):
        ledger.add_bill(Bill(id=f"B-{i}", case_id=f"C-{i}", vendor_id=vid, invoice_number=f"INV-{i}",
                             due_date=NIGHT, total_pence=amount, status="scheduled"))
        ledger.add_payment(Payment(id=f"PAY-{i}", bill_id=f"B-{i}", vendor_id=vid, amount_pence=amount, pay_on=NIGHT,
                                   status="planned", idempotency_key=f"countersign-PAY-{i}-B-{i}"))
    return ledger, bank, server, task, egress


def _runtime(tmp, ledger, bank, egress, n):
    return Runtime(ledger.rules, ledger, Gate(), egress, ControlPlane(tmp / "ctl"), Trace(tmp / f"t{n}.jsonl", f"r{n}"),
                   bank, None, today=NIGHT, smtp_port=0)


@pytest.mark.parametrize("seed", range(ROUNDS))
def test_random_crash_never_pays_twice(tmp_path, seed):
    async def scenario():
        ledger, bank, server, task, egress = await _world(tmp_path)
        rng = random.Random(seed)
        crash_at = rng.randint(1, 9)  # which bank/book step dies
        calls = {"n": 0}
        real_create = bank.create_transfer

        async def dying_create(*a, **k):
            calls["n"] += 1
            if calls["n"] == crash_at and rng.random() < 0.5:
                raise Crash("died before the request")
            result = await real_create(*a, **k)
            if calls["n"] == crash_at:
                raise Crash("died after the bank did the work, before the books were updated")
            return result

        bank.create_transfer = dying_create
        rt = _runtime(tmp_path, ledger, bank, egress, 1)
        try:
            await PayRun(rt).release_due()
        except Crash:
            pass  # the process is gone; whatever the books say is what a restart sees
        # restart: a fresh pay run with the real bank client, reading only the books
        bank.create_transfer = real_create
        for p in ledger.payments("sending"):  # a restart finds a half-finished send: look it up by key, never resend blindly
            p.status = "unknown_will_poll"
            ledger.update_payment(p)
        rt2 = _runtime(tmp_path, ledger, bank, egress, 2)
        await PayRun(rt2).release_due()
        transfers = await bank.transfers()
        await bank.close()
        server.should_exit = True
        await task
        return ledger, transfers

    ledger, transfers = asyncio.run(scenario())
    keys = [t["idempotency_key"] for t in transfers]
    assert len(keys) == len(set(keys)), "a payment went to the bank twice"
    assert len(transfers) == 3, f"expected every payment exactly once at the bank, got {len(transfers)}"
    books = sum(p.amount_pence for p in ledger.payments() if p.status in ("pending", "settled"))
    assert books == sum(t["amount_pence"] for t in transfers), "books and bank disagree"
    assert all(p.status == "pending" for p in ledger.payments())
    ledger.close()
