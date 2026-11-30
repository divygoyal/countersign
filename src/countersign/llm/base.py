"""The provider-neutral shapes every model provider returns."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

# USD per million tokens: (input, output, cache read). Free tiers and local models cost 0.
PRICES: dict[str, tuple[float, float, float]] = {
    "claude-opus-5-5": (4.00, 20.00, 0.20),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
}


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    def cost_usd(self, model: str) -> float:
        p_in, p_out, p_cache = PRICES.get(model, (0.0, 0.0, 0.0))
        return round((self.input_tokens * p_in + self.cache_write_tokens * p_in * 1.25
                      + self.cache_read_tokens * p_cache + self.output_tokens * p_out) / 1_000_000, 6)

    def to_json(self) -> dict:
        return {"in": self.input_tokens, "out": self.output_tokens, "cache_read": self.cache_read_tokens,
                "cache_write": self.cache_write_tokens}


@dataclass
class ToolCall:
    id: str
    name: str
    input: dict


@dataclass
class ToolResult:
    tool_use_id: str
    content: str
    is_error: bool = False


@dataclass
class ReadResult:
    data: dict | None  # parsed JSON, or None when the model refused or failed
    model: str
    usage: Usage = field(default_factory=Usage)
    stop_reason: str = ""
    error: str | None = None


@dataclass
class Turn:
    tool_calls: list[ToolCall]
    text: str
    stop_reason: str  # tool_use | end_turn | refusal | max_tokens | error
    model: str
    usage: Usage = field(default_factory=Usage)
    error: str | None = None

    def to_json(self) -> dict:
        return {"tool_calls": [{"id": c.id, "name": c.name, "input": c.input} for c in self.tool_calls],
                "text": self.text[:2000], "stop_reason": self.stop_reason, "model": self.model,
                "usage": self.usage.to_json(), "error": self.error}


class ClerkSession(Protocol):
    async def send(self, user_text: str) -> Turn: ...
    async def send_results(self, results: list[ToolResult]) -> Turn: ...


class Provider(Protocol):
    name: str
    reader_model: str
    clerk_model: str

    async def read(self, system: str, user: str, schema: dict, *, case_key: str) -> ReadResult: ...
    def clerk(self, system: str, tools: list[dict], *, case_key: str) -> ClerkSession: ...


def label(provider: Any) -> str:
    """How a run is labelled in its trace: never let a test double pass for a model."""
    own = getattr(provider, "label", None)
    if isinstance(own, str) and own:  # a provider that names itself exactly (e.g. the month's oracle reader)
        return own
    if provider.name == "rules":
        return "rules-only (no model): scripted Reader for the demo + rule-based Clerk"
    if provider.name == "replay":
        return f"REPLAY of recorded model answers ({provider.clerk_model})"
    return f"{provider.name}: reader={provider.reader_model}, clerk={provider.clerk_model}"
