"""The scorecard (`countersign scorecard`): the one command a judge runs first.

These tests check the scorecard's own machinery and its traces row. They never start the heavy rows: where a test
needs a row's process, a one-line Python command stands in for pytest.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from pathlib import Path

import pytest

from countersign import scorecard
from countersign.scorecard import ROWS, Row, child_env, register, run_child, run_scorecard, select_rows

PAID = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "GROQ_API_KEY", "OPENAI_COMPAT_API_KEY", "OPENAI_COMPAT_BASE_URL",
        "TELEGRAM_BOT_TOKEN", "NTFY_TOPIC", "GMAIL_ADDRESS", "GMAIL_APP_PASSWORD", "SOME_NEW_PROVIDER_API_KEY")
FAKE = "sk-not-a-real-key-0123456789abcdef"


def _quiet(*a, **k):
    pass


def _traces_row() -> dict:
    [row] = run_scorecard(only=["traces"], say=_quiet)
    return row


def _tamper(path) -> int:
    """Raise the first amount in a trace by $1, keeping the line valid JSON. Returns that line's number."""
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    for i, line in enumerate(lines):
        event = json.loads(line)
        if isinstance(event["data"].get("amount_pence"), int):
            event["data"]["amount_pence"] += 100
            lines[i] = json.dumps(event, ensure_ascii=False) + "\n"
            path.write_bytes("".join(lines).encode("utf-8"))
            return i + 1
    raise AssertionError(f"{path} has no amount to edit")


def test_the_traces_row_passes_on_the_repo():
    row = _traces_row()
    assert row["id"] == "traces" and row["ok"] is True and row["result"] == "PASS", row["detail"]
    assert {"id", "claim", "command", "ok", "seconds", "detail"} <= set(row)
    paths = [t["path"] for t in row["traces"]]
    assert "docs/demo/trace.jsonl" in paths
    assert any(p.startswith("traces/") for p in paths) and any("/traces/" in p for p in paths if p.startswith("tests/"))
    assert row["detail"] == f"{len(paths)} of {len(paths)} traces verify"


def test_a_tampered_copy_of_a_trace_fails_the_traces_row(tmp_path, monkeypatch):
    src = next(p for p in scorecard.committed_traces() if '"amount_pence"' in p.read_text(encoding="utf-8"))
    copy = tmp_path / "traces" / "copy" / "trace.jsonl"
    copy.parent.mkdir(parents=True)
    shutil.copyfile(src, copy)
    monkeypatch.setattr(scorecard, "ROOT", tmp_path)
    assert _traces_row()["ok"] is True  # the untouched copy verifies where it is

    line = _tamper(copy)  # someone raises an amount after the run
    row = _traces_row()
    assert row["ok"] is False and row["result"] == "FAIL"
    assert "traces/copy/trace.jsonl" in row["detail"] and f"line {line}:" in row["detail"]


def test_finding_no_traces_is_a_failure_not_a_pass(tmp_path, monkeypatch):
    monkeypatch.setattr(scorecard, "ROOT", tmp_path)
    row = _traces_row()
    assert row["ok"] is False and row["detail"].startswith("no trace found")


def test_only_picks_rows_by_id_or_claim_number_in_table_order():
    assert [r.id for r in select_rows(None)] == [r.id for r in ROWS]
    assert [r.id for r in select_rows(["tamper,traces"])] == ["traces", "tamper"]
    assert [r.id for r in select_rows(["crash", "7"])] == ["kill", "crash"]  # claim 7 is the kill switch
    assert [r.id for r in select_rows(["11"])] == ["traces", "tamper"]
    with pytest.raises(ValueError, match="no row or claim nope"):
        select_rows(["traces,nope"])


def test_a_rows_process_never_gets_a_paid_key(monkeypatch):
    for name in PAID:
        monkeypatch.setenv(name, FAKE)
    monkeypatch.setenv("COUNTERSIGN_OFFLINE", "")
    env = child_env()
    assert {name: env[name] for name in PAID} == dict.fromkeys(PAID, "")
    assert env["COUNTERSIGN_OFFLINE"] == "1" and FAKE not in env.values()

    # the same in a real process, started the way every test row is started
    names = [*PAID, "COUNTERSIGN_OFFLINE"]
    code, out = run_child([sys.executable, "-c",
                           f"import json, os; print(json.dumps({{k: os.environ.get(k) for k in {names!r}}}))"],
                          timeout=60)
    assert code == 0, out
    assert json.loads(out.strip().splitlines()[-1]) == {**dict.fromkeys(PAID, ""), "COUNTERSIGN_OFFLINE": "1"}
    assert FAKE not in out


def test_a_row_whose_process_dies_fails_alone_and_the_next_row_still_runs(monkeypatch):
    rows = (Row("dies", (5,), "a row whose process dies", ("tests/dies.py",)),
            Row("passes", (7,), "a row that passes", ("tests/passes.py",)))
    scripts = {"tests/dies.py": "import os; print('started', flush=True); os._exit(3)",
               "tests/passes.py": "print('3 passed in 0.01s')"}
    monkeypatch.setattr(scorecard, "ROWS", rows)
    monkeypatch.setattr(scorecard, "row_command",
                        lambda row: ([sys.executable, "-c", scripts[row.tests[0]]], "python -c ..."))
    out = run_scorecard(say=_quiet)
    assert [(r["id"], r["result"]) for r in out] == [("dies", "FAIL"), ("passes", "PASS")]
    assert out[0]["detail"] == "exit code 3: started" and out[1]["detail"] == "3 passed"


def test_ctrl_c_fails_the_running_row_and_the_rows_after_it_do_not_run(monkeypatch):
    monkeypatch.setattr(scorecard, "ROWS", tuple(Row(i, (5,), f"row {i}", (f"tests/{i}.py",))
                                                 for i in ("first", "second", "third")))

    def run_row(row, claims):
        if row.id == "second":
            raise KeyboardInterrupt
        return scorecard._result(row, claims, True, 0.0, "1 passed")

    monkeypatch.setattr(scorecard, "run_row", run_row)
    out = run_scorecard(say=_quiet)
    assert [(r["id"], r["result"], r["detail"]) for r in out] == [("first", "PASS", "1 passed"),
                                                                  ("second", "FAIL", "interrupted (Ctrl+C)")]


def test_a_row_whose_module_is_not_built_is_skipped_and_says_so(monkeypatch):
    monkeypatch.setattr(scorecard, "ROWS", (Row("future", (), "a part not built yet", ("tests/test_future.py",),
                                                needs="countersign.not_built_yet"),))
    [row] = run_scorecard(say=_quiet)
    assert row["ok"] is None and row["result"] == "SKIP"
    assert row["detail"] == "not built: countersign.not_built_yet is missing"


def test_a_row_that_hangs_is_stopped_at_its_time_limit():
    t0 = time.monotonic()
    code, out = run_child([sys.executable, "-c", "import time; print('started', flush=True); time.sleep(120)"],
                          timeout=4)
    assert code is None and "started" in out and time.monotonic() - t0 < 60
    assert scorecard.pytest_detail(code, out, timeout=4) == "stopped after 4 s, the time limit"


def test_a_rows_line_says_what_pytest_said():
    failed = ("....F.\n==== short test summary info ====\nFAILED tests/test_gate.py::test_x - AssertionError: no\n"
              "1 failed, 5 passed in 2.31s\n")
    assert scorecard.pytest_detail(1, failed) == "1 failed, 5 passed: tests/test_gate.py::test_x"
    assert scorecard.pytest_detail(0, "........\n40 passed in 62.10s (0:01:02)\n") == "40 passed"
    assert scorecard.pytest_detail(0, "........ [100%]\n") == "passed"  # pytest -qq prints no counts
    assert scorecard.pytest_detail(5, "\nno tests ran in 0.01s\n") == "no tests ran: the selection matched nothing"
    missing = f"ERROR: not found: {scorecard.ROOT / 'tests' / 'test_gate.py'}::test_gone\n\nno tests ran in 0.93s\n"
    assert scorecard.pytest_detail(4, missing) == (
        f"exit code 4: ERROR: not found: {Path('tests') / 'test_gate.py'}::test_gone")


def test_the_command_writes_json_and_markdown_and_its_exit_code_says_pass_or_fail(tmp_path, monkeypatch, capsys):
    parser = argparse.ArgumentParser(prog="countersign")
    register(parser.add_subparsers(dest="cmd", required=True))
    out = tmp_path / "out"
    a = parser.parse_args(["scorecard", "--only", "traces", "--json", str(out / "s.json"),
                           "--markdown", str(out / "s.md")])
    assert a.fn(a) == 0
    report = json.loads((out / "s.json").read_text(encoding="utf-8"))
    assert report["ok"] is True and report["failed"] == 0 and [r["id"] for r in report["rows"]] == ["traces"]
    md = (out / "s.md").read_text(encoding="utf-8")
    assert "| Row | Claim | Result | Seconds | Command |" in md and "| `traces` " in md
    assert "SCORECARD PASSED" in capsys.readouterr().out

    listed = parser.parse_args(["scorecard", "--list"])
    assert listed.fn(listed) == 0
    text = capsys.readouterr().out
    assert all(f"{row.id} " in text for row in ROWS) and "uv run countersign verify <trace>" in text
    for args in (["--only", "nope"], ["--list", "--only", "nope"]):
        unknown = parser.parse_args(["scorecard", *args])
        assert unknown.fn(unknown) == 2

    monkeypatch.setattr(scorecard, "ROOT", tmp_path / "empty")  # no traces there: the row fails, the command says so
    assert a.fn(a) == 1
    assert json.loads((out / "s.json").read_text(encoding="utf-8"))["ok"] is False


def test_every_row_cites_claims_md_and_every_test_it_runs_exists():
    table = scorecard.claims_md()
    assert table, "CLAIMS.md has no numbered claims"
    assert len({r.id for r in ROWS}) == len(ROWS)
    for row in ROWS:
        files = {t.split("::")[0] for t in row.tests}
        for n in row.claims:
            assert n in table, f"row {row.id}: CLAIMS.md has no claim {n}"
            assert not files or any(f in table[n] for f in files), f"row {row.id}: claim {n} cites none of {files}"
        if row.needs is None:
            for test in row.tests:
                path, _, name = test.partition("::")
                text = (scorecard.ROOT / path).read_text(encoding="utf-8")
                assert not name or f"def {name}(" in text, f"row {row.id}: {path} has no {name}"
