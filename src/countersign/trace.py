"""The audit trail: an append-only, hash-chained JSONL trace per run.

Every line is one event: what the agent saw, what it decided, which tool it
called, what the gate said, what came back. Each event stores the hash of the
event before it, so editing, deleting, inserting or reordering any line breaks
the chain. `countersign verify <trace>` names the first broken line.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

GENESIS = "0" * 64


def _roundtrip(obj: Any) -> Any:
    """Normalise to exactly what a reader of the file will parse back."""
    return json.loads(json.dumps(obj, ensure_ascii=False, default=str))


def _canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def event_hash(event: dict) -> str:
    body = {k: v for k, v in event.items() if k != "hash"}
    return hashlib.sha256(_canonical(body)).hexdigest()


def git_info(cwd: Path | None = None) -> dict:
    """The commit a run executed on, and whether the tree had uncommitted changes."""

    def _git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, text=True, timeout=5, check=True
        ).stdout.strip()

    try:
        return {"commit": _git("rev-parse", "HEAD"), "dirty": bool(_git("status", "--porcelain"))}
    except Exception:
        return {"commit": None, "dirty": None}


class Trace:
    """Write side of one run's trace. Thread-safe; every event is fsynced."""

    def __init__(self, path: Path, run_id: str, meta: dict | None = None):
        self.path = Path(path)
        self.run_id = run_id
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists() and self.path.stat().st_size > 0:
            raise FileExistsError(f"trace already exists, refusing to append a second run: {self.path}")
        self._fh = open(self.path, "w", encoding="utf-8", newline="\n")
        self._lock = threading.Lock()
        self._seq = 0
        self._prev = GENESIS
        self._subscribers: list[Callable[[dict], None]] = []
        self.emit("run.start", **(meta or {}))

    def subscribe(self, fn: Callable[[dict], None], *, backfill: bool = False) -> None:
        """Live monitoring hook (the dashboard's event stream).

        With ``backfill`` the subscriber first gets every event already written, as written
        (timestamp and hash included), so a viewer that starts after ``run.start`` still sees
        the whole run, each event exactly once.
        """
        with self._lock:
            if backfill:
                for event in read_events(self.path):
                    try:
                        fn(event)
                    except Exception:  # a broken viewer must never stop the agent
                        pass
            self._subscribers.append(fn)

    def emit(self, kind: str, /, **data: Any) -> dict:
        with self._lock:
            self._seq += 1
            event = _roundtrip({
                "seq": self._seq,
                "ts": round(time.time(), 6),
                "run": self.run_id,
                "kind": kind,
                "data": data,
                "prev": self._prev,
            })
            event["hash"] = event_hash(event)
            self._fh.write(json.dumps(event, ensure_ascii=False) + "\n")
            self._fh.flush()
            os.fsync(self._fh.fileno())
            self._prev = event["hash"]
            subscribers = list(self._subscribers)  # taken under the lock: a backfilled subscriber never gets an event twice
        for fn in subscribers:
            try:
                fn(event)
            except Exception:  # a broken viewer must never stop the agent
                pass
        return event

    @property
    def head(self) -> str:
        return self._prev

    def close(self, **data: Any) -> None:
        if not self._fh.closed:
            self.emit("run.end", **data)
            self._fh.close()


@dataclass
class VerifyResult:
    ok: bool
    events: int
    head: str
    error: str | None = None
    bad_line: int | None = None


def verify(path: Path, head: str | None = None) -> VerifyResult:
    """Recompute the whole chain. Any edit, insertion, reorder or deletion inside the file is caught, and so
    is a trace that stops before its run.end line (a run cut short, or lines removed from the end).

    A file rewritten from scratch, every hash recomputed, is still a consistent chain. Only a head kept
    somewhere else shows that: the terminal prints it when a run ends, and the dashboard shows it. Pass it
    as `head` (the first 8 or more characters) to check the file against it."""
    prev, n, last = GENESIS, 0, None
    with open(path, encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, start=1):
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError as e:
                return VerifyResult(False, n, prev, f"line {lineno} is not JSON: {e}", lineno)
            if event.get("prev") != prev:
                return VerifyResult(False, n, prev, f"line {lineno}: chain broken (prev hash mismatch)", lineno)
            if event.get("seq") != n + 1:
                return VerifyResult(False, n, prev, f"line {lineno}: sequence jumps to {event.get('seq')}", lineno)
            if event_hash(event) != event.get("hash"):
                return VerifyResult(False, n, prev, f"line {lineno}: content was changed after writing", lineno)
            prev, n, last = event["hash"], n + 1, event.get("kind")
    if n == 0:
        return VerifyResult(False, 0, prev, "the trace is empty")
    if last != "run.end":
        return VerifyResult(False, n, prev, f"the trace stops at event {n} ({last}) without its run.end line: "
                                            "the run was cut short, or lines were removed from the end")
    if head is not None:
        want = head.strip().lower()
        if len(want) < 8 or not prev.startswith(want):
            return VerifyResult(False, n, prev, f"the head is {prev[:16]}, not the {want[:16]} kept elsewhere: "
                                                "the file was cut or rewritten")
    return VerifyResult(True, n, prev)


def read_events(path: Path) -> list[dict]:
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]
