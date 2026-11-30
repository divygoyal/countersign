"""The OpenAI-compatible provider picks its endpoint and model ids from the environment.

Groq (GROQ_API_KEY alone) and a local Ollama keep their old defaults. OPENAI_COMPAT_MODEL names a self-hosted
model (gpt-oss-120b on our vLLM server, deploy/modal_llm.py) without touching COUNTERSIGN_READER_MODEL /
COUNTERSIGN_CLERK_MODEL, which the Claude provider also reads.
"""

from __future__ import annotations

import pytest

from countersign.llm.openai_compat import GROQ_URL, OpenAICompatProvider

VARS = ("OPENAI_COMPAT_BASE_URL", "OPENAI_COMPAT_API_KEY", "OPENAI_COMPAT_MODEL", "GROQ_API_KEY",
        "COUNTERSIGN_READER_MODEL", "COUNTERSIGN_CLERK_MODEL", "COUNTERSIGN_OPENAI_REASONING_EFFORT")
MODAL_URL = "https://example--countersign-llm-serve.modal.run/v1"


@pytest.fixture
def env(monkeypatch):
    for k in VARS:
        monkeypatch.delenv(k, raising=False)
    return monkeypatch


def test_groq_key_alone_keeps_groq_and_its_model_id(env):
    env.setenv("GROQ_API_KEY", "gsk-test")
    p = OpenAICompatProvider()
    assert str(p.client.base_url).rstrip("/") == GROQ_URL
    assert p.reader_model == p.clerk_model == "openai/gpt-oss-120b"
    assert p.extra(p.clerk_model) == {"reasoning_effort": "low"}


def test_another_endpoint_without_a_model_name_keeps_the_ollama_default(env):
    env.setenv("OPENAI_COMPAT_BASE_URL", "http://localhost:11434/v1")
    p = OpenAICompatProvider()
    assert p.reader_model == p.clerk_model == "gpt-oss:20b"


def test_openai_compat_model_names_the_self_hosted_model_in_both_roles(env):
    env.setenv("OPENAI_COMPAT_BASE_URL", MODAL_URL)
    env.setenv("OPENAI_COMPAT_API_KEY", "test-key")
    env.setenv("OPENAI_COMPAT_MODEL", "openai/gpt-oss-120b")
    env.setenv("COUNTERSIGN_READER_MODEL", "claude-opus-5-5")  # set for the Claude provider; ignored here
    env.setenv("COUNTERSIGN_CLERK_MODEL", "claude-opus-5-5")
    p = OpenAICompatProvider()
    assert str(p.client.base_url).rstrip("/") == MODAL_URL
    assert p.client.api_key == "test-key"
    assert p.reader_model == p.clerk_model == "openai/gpt-oss-120b"
    assert p.extra(p.reader_model) == {"reasoning_effort": "low"}


def test_shared_overrides_still_apply_when_openai_compat_model_is_unset(env):
    env.setenv("GROQ_API_KEY", "gsk-test")
    env.setenv("COUNTERSIGN_READER_MODEL", "llama-3.3-70b-versatile")
    p = OpenAICompatProvider()
    assert p.reader_model == "llama-3.3-70b-versatile"
    assert p.clerk_model == "openai/gpt-oss-120b"
