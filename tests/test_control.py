import asyncio
import time

import pytest

from countersign.control import ControlPlane, Killed


def test_kill_and_rearm(tmp_path):
    cp = ControlPlane(tmp_path)
    cp.check()
    cp.kill("test", "pytest")
    with pytest.raises(Killed):
        cp.check()
    cp.rearm("pytest")
    cp.check()


def test_stop_file_kills(tmp_path):
    cp = ControlPlane(tmp_path)
    (tmp_path / "STOP").touch()
    with pytest.raises(Killed):
        cp.check()
    cp.rearm("pytest")
    cp.check()


def test_stop_cancels_inflight_call_and_runs_compensation(tmp_path):
    async def scenario():
        cp = ControlPlane(tmp_path)
        events, voided = [], []
        cp.on_event(lambda kind, data: events.append(kind))

        async def void_pending(st):
            voided.append(st.reason)
            return {"voided": 3}

        cp.add_compensation("void_pending_transfers", void_pending)
        cp.start()

        async def slow_bank_call():
            await asyncio.sleep(30)
            return "finished"  # must never get here

        async def owner_presses_stop():
            await asyncio.sleep(0.2)
            ControlPlane(tmp_path).kill("owner pressed STOP", "cli")  # as if from another process

        t0 = time.perf_counter()
        asyncio.get_running_loop().create_task(owner_presses_stop())
        with pytest.raises(Killed):
            await cp.run(slow_bank_call(), "bank.create_transfer")
        await cp.quiesce()
        elapsed = time.perf_counter() - t0
        await cp.stop_watching()
        return elapsed, events, voided

    elapsed, events, voided = asyncio.run(scenario())
    assert elapsed < 1.0, elapsed  # 0.2 s until STOP, then at most one 0.1 s poll
    assert "kill.cancelled_call" in events
    assert "kill.compensation" in events and "kill.done" in events
    assert voided == ["owner pressed STOP"]


def test_no_new_call_starts_after_kill(tmp_path):
    async def scenario():
        cp = ControlPlane(tmp_path)
        cp.kill("already stopped", "pytest")

        async def call():
            return "ran"

        with pytest.raises(Killed):
            await cp.run(call(), "anything")

    asyncio.run(scenario())
