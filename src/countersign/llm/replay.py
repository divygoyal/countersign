"""Replay: re-run the model answers recorded in a trace, with no API key.

Everything else (X-ray, checks, gate, bank, mailbox, kill switch, trace) runs for
real on your machine; only the model's answers are reused, in order, per case.
Every replayed run says REPLAY in its trace and on screen.
"""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path

from ..trace import read_events
from .base import ReadResult, ToolCall, ToolResult, Turn, Usage


class ReplayProvider:
    name = "replay"

    def __init__(self, trace_path: Path):
        self.reads: dict[str, list[dict]] = defaultdict(list)
        self.turns: dict[str, list[dict]] = defaultdict(list)
        self.reader_model = self.clerk_model = "unknown"
        for ev in read_events(Path(trace_path)):
            d = ev["data"]
            if ev["kind"] == "llm.read":
                self.reads[d["case_key"]].append(d)
                self.reader_model = d.get("model", self.reader_model)
            elif ev["kind"] == "llm.turn":
                self.turns[d["case_key"]].append(d["turn"])
                self.clerk_model = d["turn"].get("model", self.clerk_model)

    async def read(self, system: str, user: str, schema: dict, *, case_key: str) -> ReadResult:
        if not self.reads.get(case_key):
            return ReadResult(None, "replay", stop_reason="error", error="no recorded Reader answer for this message")
        d = self.reads[case_key].pop(0)
        return ReadResult(d.get("data"), d.get("model", "replay"), Usage(), d.get("stop_reason", ""), d.get("error"))

    def clerk(self, system: str, tools: list[dict], *, case_key: str) -> "_ReplayClerk":
        return _ReplayClerk(self.turns.get(case_key, []))


class _ReplayClerk:
    def __init__(self, turns: list[dict]):
        self.turns = list(turns)

    def _next(self) -> Turn:
        if not self.turns:
            return Turn([], "", "error", "replay", error="no more recorded Clerk turns for this case")
        t = self.turns.pop(0)
        calls = [ToolCall(c["id"], c["name"], c["input"]) for c in t.get("tool_calls", [])]
        return Turn(calls, t.get("text", ""), t.get("stop_reason", ""), t.get("model", "replay"))

    async def send(self, user_text: str) -> Turn:
        return self._next()

    async def send_results(self, results: list[ToolResult]) -> Turn:
        return self._next()
