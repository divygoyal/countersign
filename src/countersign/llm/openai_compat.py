"""Any OpenAI-compatible endpoint: Groq's free tier, NVIDIA NIM, OpenRouter, a local Ollama, or our own
vLLM server on a Modal GPU (deploy/modal_llm.py).

Used for development at zero cost and for the model-swap test (do the guarantees
still hold with a different, weaker model?). Claude is never called through this
file; it has its own provider on the official Anthropic SDK.
"""

from __future__ import annotations

import asyncio
import json
import os

import openai

RATE_LIMIT_WAITS = 20  # free tiers count tokens per minute; wait it out instead of failing the case


async def _patient(call):
    """Retry 429s using the server's own retry-after; any other error goes straight back to the caller."""
    for attempt in range(RATE_LIMIT_WAITS):
        try:
            return await call()
        except openai.RateLimitError as e:
            wait = 8.0
            try:
                wait = float(e.response.headers.get("retry-after", wait))
            except (TypeError, ValueError, AttributeError):
                pass
            await asyncio.sleep(min(max(wait, 1.0), 60.0) + 0.5)
    return await call()

from .base import ReadResult, ToolCall, ToolResult, Turn, Usage

GROQ_URL = "https://api.groq.com/openai/v1"


def _usage(u) -> Usage:
    return Usage(input_tokens=getattr(u, "prompt_tokens", 0) or 0, output_tokens=getattr(u, "completion_tokens", 0) or 0)


def _to_openai_tools(tools: list[dict]) -> list[dict]:
    return [{"type": "function", "function": {"name": t["name"], "description": t["description"],
                                              "parameters": t["input_schema"]}} for t in tools]


class OpenAICompatProvider:
    name = "openai"

    def __init__(self) -> None:
        base = os.environ.get("OPENAI_COMPAT_BASE_URL") or (GROQ_URL if os.environ.get("GROQ_API_KEY") else None)
        key = os.environ.get("OPENAI_COMPAT_API_KEY") or os.environ.get("GROQ_API_KEY") or "not-needed"
        self.client = openai.AsyncOpenAI(base_url=base, api_key=key, max_retries=3, timeout=120.0)
        default = "openai/gpt-oss-120b" if base == GROQ_URL else "gpt-oss:20b"
        # OPENAI_COMPAT_MODEL names the model for this provider only, in both roles (e.g. our own vLLM server,
        # deploy/modal_llm.py). COUNTERSIGN_*_MODEL are shared with the Claude provider, so they come second here.
        own = os.environ.get("OPENAI_COMPAT_MODEL")
        self.reader_model = own or os.environ.get("COUNTERSIGN_READER_MODEL") or default
        self.clerk_model = own or os.environ.get("COUNTERSIGN_CLERK_MODEL") or default
        # gpt-oss spends most of its output on hidden reasoning; free tiers cap tokens per day
        self.reasoning = os.environ.get("COUNTERSIGN_OPENAI_REASONING_EFFORT", "low")

    def extra(self, model: str) -> dict:
        return {"reasoning_effort": self.reasoning} if "gpt-oss" in model and self.reasoning else {}

    async def read(self, system: str, user: str, schema: dict, *, case_key: str) -> ReadResult:
        try:
            resp = await _patient(lambda: self.client.chat.completions.create(
                model=self.reader_model,
                messages=[{"role": "system", "content": system + "\n\nReply with one JSON object matching this "
                           "JSON Schema, and nothing else:\n" + json.dumps(schema)},
                          {"role": "user", "content": user}],
                response_format={"type": "json_object"},
                **self.extra(self.reader_model),
            ))
        except (openai.APIStatusError, openai.APIConnectionError) as e:
            return ReadResult(None, self.reader_model, stop_reason="error", error=f"{type(e).__name__}: {e}")
        msg = resp.choices[0].message
        try:
            return ReadResult(json.loads(msg.content or ""), resp.model, _usage(resp.usage),
                              resp.choices[0].finish_reason or "")
        except json.JSONDecodeError as e:
            return ReadResult(None, resp.model, _usage(resp.usage), "error", f"invalid JSON: {e}")

    def clerk(self, system: str, tools: list[dict], *, case_key: str) -> "_OpenAIClerk":
        return _OpenAIClerk(self, system, _to_openai_tools(tools))


class _OpenAIClerk:
    def __init__(self, p: OpenAICompatProvider, system: str, tools: list[dict]):
        self.p, self.tools = p, tools
        self.messages: list[dict] = [{"role": "system", "content": system}]

    async def _call(self) -> Turn:
        try:
            resp = await _patient(lambda: self.p.client.chat.completions.create(
                model=self.p.clerk_model, messages=self.messages, tools=self.tools, tool_choice="auto",
                **self.p.extra(self.p.clerk_model)))
        except (openai.APIStatusError, openai.APIConnectionError) as e:
            return Turn([], "", "error", self.p.clerk_model, error=f"{type(e).__name__}: {e}")
        choice = resp.choices[0]
        msg = choice.message
        self.messages.append(msg.model_dump(exclude_none=True))
        calls = []
        for tc in msg.tool_calls or []:
            try:
                args = json.loads(tc.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {"_unparseable_arguments": tc.function.arguments}
            calls.append(ToolCall(tc.id, tc.function.name, args))
        stop = "tool_use" if calls else ("end_turn" if choice.finish_reason == "stop" else choice.finish_reason or "")
        return Turn(calls, msg.content or "", stop, resp.model, _usage(resp.usage))

    async def send(self, user_text: str) -> Turn:
        self.messages.append({"role": "user", "content": user_text})
        return await self._call()

    async def send_results(self, results: list[ToolResult]) -> Turn:
        for r in results:
            self.messages.append({"role": "tool", "tool_call_id": r.tool_use_id,
                                  "content": ("ERROR: " if r.is_error else "") + r.content})
        return await self._call()
