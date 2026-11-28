"""The kill-switch benchmark's own guarantees, on a short run: after STOP no money moves,
nothing is left pending, and a press during settlement voids what was at risk."""

from __future__ import annotations

import asyncio

from countersign.killbench import run_killbench


def test_two_presses_stop_everything_and_move_no_money(tmp_path):
    s = asyncio.run(run_killbench(tmp_path, presses=2, seed=3, window=2.0, say=lambda *a, **k: None))
    assert s["counted"] == 2 and s["traces_ok"]
    assert s["money_moved_after_stop"] == 0 and s["left_pending"] == 0
    assert s["voided"] >= 1  # the second press lands while transfers are pending at the bank
    assert s["settlement"]["total_ms"]["max"] < 3000
