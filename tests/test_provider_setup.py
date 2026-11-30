"""Model setup that a judge hits first: keys in .env, and a clear error without one.

Found by the first live Claude run (29 Nov): `countersign eval --model anthropic`
built its model client before .env was loaded, so the client had no key and the
SDK raised a TypeError. With `--model auto` the same order quietly picked the
rules-only model for the first case and Claude for the rest.
"""

from __future__ import annotations

import os

import pytest

import countersign.world.seed as seed
from countersign import cli
from countersign.runner import make_provider


def test_tests_never_see_a_paid_key():
    assert not os.environ.get("ANTHROPIC_API_KEY") and not os.environ.get("GROQ_API_KEY")
    assert make_provider("auto", None).name == "rules"


def test_anthropic_without_a_key_stops_with_a_clear_message(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    with pytest.raises(SystemExit, match="ANTHROPIC_API_KEY"):
        make_provider("anthropic", None)


def test_cli_loads_dotenv_before_any_command_runs(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("COUNTERSIGN_DOTENV_PROBE=loaded\n", encoding="utf-8")
    monkeypatch.setattr(seed, "ROOT", tmp_path)
    monkeypatch.setenv("COUNTERSIGN_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("COUNTERSIGN_DOTENV_PROBE", "unset")  # recorded, so teardown removes it
    monkeypatch.delenv("COUNTERSIGN_DOTENV_PROBE")
    cli.main(["status"])
    assert os.environ.get("COUNTERSIGN_DOTENV_PROBE") == "loaded"


def test_replay_on_its_own_replays_instead_of_falling_back_to_rules(tmp_path):
    """`countersign demo --replay <trace>` used to need `--model replay` too, and without it quietly ran
    rules-only. .env.example even showed the short form."""
    trace = seed.ROOT / "traces" / "demo-night-claude-opus-5-5" / "trace.jsonl"
    assert make_provider("auto", str(trace)).name == "replay"
    assert make_provider("auto", None).name == "rules"
