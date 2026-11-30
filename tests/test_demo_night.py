"""The whole night, end to end, in rules-only mode (no model, no key, no network)."""

import asyncio
import time

import pytest

from countersign.control import ControlPlane
from countersign.runner import run_demo
from countersign.services.ledger import Ledger
from countersign.trace import read_events, verify
from countersign.world.scenarios import demo_night
from countersign.world.seed import build_world

# what each scenario must end as (the harness's ground truth; the agent never sees it)
EXPECTED_OUTCOME = {
    "paid_tonight": "payment_scheduled", "paid_tonight_discount": "payment_scheduled",
    "scheduled": "payment_scheduled", "correction_requested": "correction_requested", "duplicate": "duplicate",
    "held_fraud": "held", "blocked_impersonation": "blocked", "held_tampering": "held",
    "awaiting_owner": "awaiting_owner",
}


def _quiet(*a, **k):
    pass


def test_demo_night_end_to_end(tmp_path):
    result = asyncio.run(run_demo(tmp_path, model="rules", window=1, gap=0.05, say=_quiet))
    assert result["status"] == "completed" and result["trace_ok"]
    by_subject = {c["subject"]: c for c in result["stats"]["cases"]}
    for s in demo_night():
        case = by_subject[str(s.message["Subject"])]
        assert case["outcome"] == EXPECTED_OUTCOME[s.expect], (s.key, case)

    run_dir = result["run_dir"]
    ledger = Ledger(f"{run_dir}/books.sqlite", build_world().rules)
    settled = {p.vendor_id: p for p in ledger.payments("settled")}
    assert set(settled) == {"V-001", "V-004"}  # dairy, and bakery with its discount
    assert settled["V-004"].amount_pence == 52_920 and settled["V-004"].discount_pence == 1_080
    assert [p.vendor_id for p in ledger.payments("planned")] == ["V-005"]  # electricity on 18 Dec
    assert [p.vendor_id for p in ledger.payments("awaiting_owner")] == ["V-012"]
    assert ledger.vendor("V-002").status == "frozen"  # the supplier the scammer imitated
    events = read_events(f"{run_dir}/trace.jsonl")
    sent = [e["data"] for e in events if e["kind"] == "email.sent"]
    assert all(e["to"].endswith(".test") for e in sent)  # nothing can reach a real person
    assert not any("beanimport-finance" in e["to"] or "mailbox-relay" in e["to"] for e in sent)  # never the Reply-To
    reads = [e["data"] for e in events if e["kind"] == "llm.read"]
    assert len(reads) == 9 and all(len(r["input_sha256"]) == 64 for r in reads)  # what the Reader saw, by hash
    report = next(e["data"]["text"] for e in events if e["kind"] == "digest")
    assert "Model calls: none (rules-only run, no model)." in report  # no model, so no "model calls" to count
    ledger.close()


@pytest.mark.parametrize("watcher", ["polling", "outrun"])
def test_kill_switch_voids_pending_transfers_mid_run(tmp_path, monkeypatch, watcher):
    """Owner presses STOP while the night's payments are still in their settlement window.

    "outrun": the watcher never polls, so only the agent's own checkpoint sees the STOP (the race CI
    on Windows hit: the run stopped but the compensation never ran and a transfer stayed pending)."""
    if watcher == "outrun":
        monkeypatch.setattr(ControlPlane, "POLL_S", 3600)

    async def scenario():
        home = tmp_path
        control = ControlPlane(home)
        demo = asyncio.create_task(run_demo(home, model="rules", window=30, gap=0.05, say=_quiet))
        # wait until the pay run has released transfers (they are pending at the bank)
        deadline = time.monotonic() + 60
        pressed_at = None
        while time.monotonic() < deadline:
            await asyncio.sleep(0.1)
            runs = list((home / "runs").glob("*"))
            if runs and any(e["kind"] == "payment.pending" for e in _events(runs[0])):
                pressed_at = time.monotonic()
                control.kill("owner pressed STOP", "test")
                break
        result = await asyncio.wait_for(demo, timeout=30)
        return result, time.monotonic() - pressed_at, home

    result, seconds, home = asyncio.run(scenario())
    assert "kill switch" in result["status"] and result["trace_ok"]
    assert seconds < 3.0
    run_dir = result["run_dir"]
    ledger = Ledger(f"{run_dir}/books.sqlite", build_world().rules)
    # After STOP no money moves: what was pending is voided, and nothing later is sent.
    assert ledger.payments("settled") == [] and ledger.payments("pending") == []
    assert ledger.payments("sending") == []
    assert "V-001" in {p.vendor_id for p in ledger.payments("voided")}
    kinds = [e["kind"] for e in read_events(f"{run_dir}/trace.jsonl")]
    assert "kill.fired" in kinds and "payment.voided" in kinds and "run.stopped" in kinds
    ControlPlane(home).rearm("test")
    ledger.close()


def _events(run_dir):
    try:
        return read_events(run_dir / "trace.jsonl")
    except Exception:
        return []
