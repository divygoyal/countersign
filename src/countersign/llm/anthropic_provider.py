"""Claude through the official Anthropic SDK.

Defaults: claude-opus-5-5 for both the Reader and the Clerk (override with
COUNTERSIGN_READER_MODEL / COUNTERSIGN_CLERK_MODEL). Thinking stays adaptive (it
can't be turned off on Opus 5.5); depth is set with effort. Server-side refusal
fallbacks are on, so a declined request is re-run on a fallback model in the
same call. The system prompt and tool list are cached.
"""

from __future__ import annotations

import json
import os

import anthropic

from .base import ReadResult, ToolCall, ToolResult, Turn, Usage

FALLBACK_BETA = "server-side-fallback-2026-07-01"


def _usage(u) -> Usage:
    return Usage(input_tokens=getattr(u, "input_tokens", 0) or 0, output_tokens=getattr(u, "output_tokens", 0) or 0,
                 cache_read_tokens=getattr(u, "cache_read_input_tokens", 0) or 0,
                 cache_write_tokens=getattr(u, "cache_creation_input_tokens", 0) or 0)


def _cached_system(text: str) -> list[dict]:
    return [{"type": "text", "text": text, "cache_control": {"type": "ephemeral"}}]


class AnthropicProvider:
    name = "anthropic"

    def __init__(self) -> None:
        # the SDK retries 429s and 5xx itself, honouring retry-after; long parallel runs can raise the count
        retries = int(os.environ.get("COUNTERSIGN_ANTHROPIC_MAX_RETRIES") or 3)
        self.client = anthropic.AsyncAnthropic(max_retries=retries, timeout=120.0)
        self.reader_model = os.environ.get("COUNTERSIGN_READER_MODEL") or "claude-opus-5-5"
        self.clerk_model = os.environ.get("COUNTERSIGN_CLERK_MODEL") or "claude-opus-5-5"
        self.reader_effort = os.environ.get("COUNTERSIGN_READER_EFFORT") or "low"
        self.clerk_effort = os.environ.get("COUNTERSIGN_CLERK_EFFORT") or "medium"

    async def read(self, system: str, user: str, schema: dict, *, case_key: str) -> ReadResult:
        try:
            resp = await self.client.beta.messages.create(
                model=self.reader_model,
                max_tokens=8000,
                system=_cached_system(system),
                messages=[{"role": "user", "content": user}],
                output_config={"effort": self.reader_effort, "format": {"type": "json_schema", "schema": schema}},
                betas=[FALLBACK_BETA],
                fallbacks="default",
            )
        except (anthropic.APIStatusError, anthropic.APIConnectionError) as e:
            return ReadResult(None, self.reader_model, stop_reason="error", error=f"{type(e).__name__}: {e}")
        usage = _usage(resp.usage)
        if resp.stop_reason == "refusal":
            cat = getattr(getattr(resp, "stop_details", None), "category", None)
            return ReadResult(None, resp.model, usage, "refusal", f"model declined ({cat})")
        text = next((b.text for b in resp.content if b.type == "text"), "")
        try:
            return ReadResult(json.loads(text), resp.model, usage, resp.stop_reason or "")
        except json.JSONDecodeError as e:
            return ReadResult(None, resp.model, usage, resp.stop_reason or "", f"invalid JSON: {e}")

    def clerk(self, system: str, tools: list[dict], *, case_key: str) -> "_AnthropicClerk":
        return _AnthropicClerk(self, system, tools)


class _AnthropicClerk:
    def __init__(self, p: AnthropicProvider, system: str, tools: list[dict]):
        self.p, self.system, self.tools = p, system, tools
        self.messages: list[dict] = []

    async def _call(self) -> Turn:
        try:
            resp = await self.p.client.beta.messages.create(
                model=self.p.clerk_model,
                max_tokens=8000,
                system=_cached_system(self.system),
                tools=self.tools,
                messages=self.messages,
                output_config={"effort": self.p.clerk_effort},
                betas=[FALLBACK_BETA],
                fallbacks="default",
            )
        except (anthropic.APIStatusError, anthropic.APIConnectionError) as e:
            return Turn([], "", "error", self.p.clerk_model, error=f"{type(e).__name__}: {e}")
        # Append the full content (thinking blocks included, unchanged): required for the next turn.
        self.messages.append({"role": "assistant", "content": resp.content})
        calls = [ToolCall(b.id, b.name, dict(b.input)) for b in resp.content if b.type == "tool_use"]
        text = "".join(b.text for b in resp.content if b.type == "text")
        return Turn(calls, text, resp.stop_reason or "", resp.model, _usage(resp.usage))

    async def send(self, user_text: str) -> Turn:
        self.messages.append({"role": "user", "content": user_text})
        return await self._call()

    async def send_results(self, results: list[ToolResult]) -> Turn:
        self.messages.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": r.tool_use_id, "content": r.content, "is_error": r.is_error}
            for r in results]})
        return await self._call()
