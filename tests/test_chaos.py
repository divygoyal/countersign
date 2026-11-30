"""A whole run against a bank that fails calls and loses replies.

The README offers `--fail-rate 0.3 --drop-rate 0.2`; this holds that run to what it promises. The bank's
failures are seeded, so the run is the same every time: one call is refused outright (503), and one
transfer is made but its reply is lost (504). Both are retried with the same idempotency key, every
retry is in the trace, and each bill is paid exactly once.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

from countersign.runner import run_demo


def _quiet(*a, **k):
    pass


def test_a_failing_bank_is_retried_in_the_open_and_nothing_is_paid_twice(tmp_path):
    result = asyncio.run(run_demo(tmp_path, model="rules", window=1, gap=0.05, fail_rate=0.3, drop_rate=0.2, say=_quiet))
    assert result["status"] == "completed" and result["trace_ok"]
    run_dir = Path(result["run_dir"])
    events = [json.loads(x) for x in (run_dir / "trace.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
    retries = [e["data"] for e in events if e["kind"] == "bank.retry"]
    assert retries and all(r["attempt"] >= 1 and r["why"] for r in retries)  # every retry is visible
    assert any("504" in r["why"] for r in retries)  # a transfer was made and its reply lost: the dangerous case

    with sqlite3.connect(run_dir / "bank.sqlite") as bank:
        transfers = bank.execute("select status, count(*) from transfers group by status").fetchall()
    assert dict(transfers) == {"settled": 2}  # the dairy and the bakery, once each
    settled = [e["data"]["payment_id"] for e in events if e["kind"] == "payment.settled"]
    assert sorted(settled) == ["PAY-0001", "PAY-0002"]
