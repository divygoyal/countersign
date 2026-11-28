"""Run control: the kill switch.

One action stops everything, immediately, mid-run. It can come from:
  * `countersign stop` (CLI) or the STOP button on the dashboard,
  * a file named STOP in the run folder,
  * the owner's phone (ntfy), or
  * an automatic tripwire (a secret seen in outbound data, a blown budget...).

All of them end up in the same state file, which every agent process watches
every 100 ms. When the switch fires, the process:
  1. cancels every in-flight tool call (the HTTP request is dropped, not finished),
  2. stops passing new tool calls (the gate denies everything while killed),
  3. runs compensations, e.g. voiding every bank transfer still pending, and
  4. records all of it in the trace.
Nothing runs again until a human re-arms it with `countersign rearm`.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Coroutine


class Killed(Exception):
    """The kill switch fired. Raised inside the agent at the next checkpoint or mid-call."""


@dataclass
class ControlState:
    state: str = "armed"  # "armed" | "killed"
    reason: str = ""
    by: str = ""
    at: float = 0.0


Compensation = Callable[[ControlState], Awaitable[Any]]
Listener = Callable[[str, dict], None]


class ControlPlane:
    POLL_S = 0.1

    def __init__(self, home: Path):
        self.home = Path(home)
        self.home.mkdir(parents=True, exist_ok=True)
        self.state_file = self.home / "control.json"
        self.stop_file = self.home / "STOP"
        self._tasks: set[asyncio.Task] = set()
        self._compensations: list[tuple[str, Compensation]] = []
        self._listeners: list[Listener] = []
        self._fired: ControlState | None = None
        self._watcher: asyncio.Task | None = None
        self._quiesced: asyncio.Event | None = None

    # ---- state shared across processes -------------------------------------------------

    def read(self) -> ControlState:
        if self.stop_file.exists():
            return ControlState("killed", "STOP file present", "stop-file", self.stop_file.stat().st_mtime)
        try:
            return ControlState(**json.loads(self.state_file.read_text(encoding="utf-8")))
        except (FileNotFoundError, json.JSONDecodeError, TypeError):
            return ControlState()

    def _write(self, st: ControlState) -> None:
        tmp = self.state_file.with_name("control.json.tmp")
        tmp.write_text(json.dumps(asdict(st)), encoding="utf-8")
        os.replace(tmp, self.state_file)  # atomic on Windows and POSIX

    def kill(self, reason: str, by: str) -> ControlState:
        """Fire the switch (any process). The running agent reacts within POLL_S."""
        st = ControlState("killed", reason, by, time.time())
        self._write(st)
        return st

    def rearm(self, by: str) -> ControlState:
        """Only a human does this, from the CLI. The agent never re-arms itself."""
        if self.stop_file.exists():
            self.stop_file.unlink()
        st = ControlState("armed", "", by, time.time())
        self._write(st)
        self._fired = None
        return st

    @property
    def killed(self) -> bool:
        return self._fired is not None or self.read().state == "killed"

    def check(self) -> None:
        """Checkpoint: call before every step and every tool call."""
        if self._fired is not None:
            raise Killed(self._fired.reason)
        st = self.read()
        if st.state == "killed":
            raise Killed(st.reason)

    # ---- in-process wiring -----------------------------------------------------------

    def on_event(self, fn: Listener) -> None:
        """Receives ('kill.fired' | 'kill.cancelled_call' | 'kill.compensation', details)."""
        self._listeners.append(fn)

    def add_compensation(self, name: str, fn: Compensation) -> None:
        self._compensations.append((name, fn))

    def _emit(self, kind: str, **data: Any) -> None:
        for fn in list(self._listeners):
            try:
                fn(kind, data)
            except Exception:
                pass

    async def run(self, coro: Coroutine[Any, Any, Any], label: str = "call") -> Any:
        """Run one tool call so the kill switch can cancel it mid-flight."""
        try:
            self.check()
        except Killed:
            coro.close()
            raise
        task = asyncio.ensure_future(coro)
        task.set_name(label)
        self._tasks.add(task)
        try:
            return await task
        except asyncio.CancelledError:
            if self._fired is not None:
                raise Killed(self._fired.reason) from None
            raise
        finally:
            self._tasks.discard(task)

    async def watch(self) -> None:
        while True:
            if self._fired is None:
                st = self.read()
                if st.state == "killed":
                    await self.fire(st)
            await asyncio.sleep(self.POLL_S)

    def start(self) -> None:
        if self._watcher is None:
            self._watcher = asyncio.get_running_loop().create_task(self.watch(), name="kill-switch-watcher")

    async def stop_watching(self) -> None:
        if self._watcher is not None:
            await self.quiesce(fire_if_stopped=False)  # never cut a running compensation short
            self._watcher.cancel()
            try:
                await self._watcher
            except asyncio.CancelledError:
                pass
            self._watcher = None

    async def trip(self, reason: str) -> None:
        """Automatic tripwire: same effect as the STOP button, from inside the process."""
        await self.fire(self.kill(reason, "tripwire"))

    @property
    def fired(self) -> ControlState | None:
        """The STOP this process has acted on, if any."""
        return self._fired

    async def quiesce(self, fire_if_stopped: bool = True) -> None:
        """Make sure a STOP is fully handled before the run winds down.

        The agent's own checkpoint (`check()`) reads the state file too, so it can see a STOP
        before the watcher's next poll. Then nothing has fired yet, and the compensations
        (voiding pending transfers) would never run: so fire it here. If a fire is already
        under way (in the watcher), wait for it to finish. Found by CI on Windows, where the
        checkpoint won that race and a transfer was left pending at the bank.
        """
        if self._fired is None:
            if fire_if_stopped:
                st = self.read()
                if st.state == "killed":
                    await self.fire(st)
            return
        if self._quiesced is not None:
            await self._quiesced.wait()

    async def fire(self, st: ControlState) -> None:
        if self._fired is not None:
            return
        self._fired = st
        self._quiesced = asyncio.Event()
        t0 = time.perf_counter()
        self._emit("kill.fired", reason=st.reason, by=st.by, at=st.at)
        for task in list(self._tasks):
            if not task.done():
                task.cancel()
                self._emit("kill.cancelled_call", call=task.get_name())
        for name, comp in self._compensations:
            try:
                result = await comp(st)
                self._emit("kill.compensation", name=name, ok=True, result=result)
            except Exception as e:  # keep going: one failed compensation must not block the others
                self._emit("kill.compensation", name=name, ok=False, error=repr(e))
        self._emit("kill.done", ms=round((time.perf_counter() - t0) * 1000, 1))
        self._quiesced.set()
