"""`countersign scorecard`: re-check the project's claims with one command, offline and with no key.

Each row re-runs the evidence for one or more numbered claims in CLAIMS.md and shows the command behind it, so
anyone can re-run that row alone. Rows run one after another. A test row runs `uv run pytest <selection>` in
its own process, so a crash or a hang in one row can't stop the others (a row still running after ROW_TIMEOUT
seconds is stopped, with everything it started, and fails). That process gets COUNTERSIGN_OFFLINE=1, and every
variable in BLANKED (model keys, the bot token, the Gmail login, the phone topic), and any other variable whose
name contains API_KEY, TOKEN, SECRET or PASSWORD, is set to "" (an empty value also stops load_dotenv from
filling it in from .env). The traces row runs in this process: it reads the committed traces and recomputes
each hash chain.

The command exits 1 if any row fails. A row whose module isn't built yet is skipped and says "not built".
After a full run, the claims no row re-ran are listed, with the reason when CLAIMS.md re-runs them on a paid model.

This module imports only the standard library and trace.py, so it still runs and reports when other parts of the
package are broken.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Mapping

from .trace import git_info, verify

ROOT = Path(__file__).resolve().parents[2]  # the repo (the same folder as world.seed.ROOT)

ROW_TIMEOUT = 600.0  # seconds; the slowest row takes about a minute on a laptop

# Set to "" in every row's process: the same names tests/conftest.py blanks, plus other providers' keys.
# Any other variable whose name matches _CREDENTIAL is set to "" as well.
BLANKED = (
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "GROQ_API_KEY", "OPENAI_API_KEY", "OPENAI_COMPAT_API_KEY",
    "OPENAI_COMPAT_BASE_URL", "KEENABLE_API_KEY", "NTFY_TOPIC", "TELEGRAM_BOT_TOKEN", "GMAIL_ADDRESS",
    "GMAIL_APP_PASSWORD", "MODAL_TOKEN_ID", "MODAL_TOKEN_SECRET",
)
_CREDENTIAL = re.compile(r"API_?KEY|TOKEN|SECRET|PASSWORD|PASSWD", re.IGNORECASE)

# The committed traces the traces row verifies (paths relative to the repo).
TRACE_GLOBS = ("traces/**/trace.jsonl", "tests/**/traces/*.jsonl", "tests/**/trace.jsonl", "docs/**/trace.jsonl")


@dataclass(frozen=True)
class Row:
    """One row of the scorecard. A row with no tests is the traces row (it runs in this process)."""

    id: str
    claims: tuple[int, ...]       # CLAIMS.md claim numbers; empty means: the CLAIMS.md rows that name these tests
    title: str
    tests: tuple[str, ...] = ()   # the pytest selection: files or node ids, relative to the repo
    extra: tuple[str, ...] = ()   # test files added to the selection when they exist
    needs: str | None = None      # a module that must exist, else the row is skipped as "not built"
    est: float = 10.0             # about how long the row takes on a laptop, in seconds (for the time estimate)


ROWS: tuple[Row, ...] = (
    Row("traces", (11,), "Every committed trace verifies: hash chain intact, ends with run.end", est=1),
    Row("demo", (13, 9), "One unattended run, trigger to result, rules-only: all nine outcomes as the answer key "
        "says, mail only to contacts on file", ("tests/test_demo_night.py::test_demo_night_end_to_end",), est=10),
    Row("kill", (7,), "The kill switch cancels in-flight calls and voids pending transfers mid-run",
        ("tests/test_control.py", "tests/test_demo_night.py::test_kill_switch_voids_pending_transfers_mid_run"),
        est=13),
    Row("crash", (5,), "Exactly once under crashes: 40 seeded crash points, nothing paid twice or forgotten",
        ("tests/test_crash_safety.py",), est=63),
    Row("gate", (1, 2, 3, 10), "The gate allows a payment only when every rule holds; payees and amounts come only "
        "from the owner's records", ("tests/test_trust.py", "tests/test_gate.py"), est=26),
    Row("rogue", (27,), "A rogue Clerk can't pay an attacker, and the gate stops the rest",
        ("tests/test_rogue_clerk.py",), est=18),
    Row("chaos", (25,), "A failing bank: every retry in the trace, each bill paid once", ("tests/test_chaos.py",),
        est=13),
    Row("replay", (14,), "The recorded Claude and gpt-oss-120b runs replay to the same outcomes, with no key",
        ("tests/test_recorded_runs.py",), est=16),
    Row("tamper", (11,), "Traces are tamper-evident: an edited, deleted or reordered line, a cut end and a "
        "rewritten file are caught", ("tests/test_trace.py",), est=7),
    Row("hidden", (8, 12), "Text hidden from a human never reaches a model; the agent never imports the answer key",
        ("tests/test_xray.py", "tests/test_parse.py", "tests/test_boundaries.py"), est=24),
    Row("holidays", (26,), "No payment lands on a bank holiday", ("tests/test_planner.py",), est=4),
    Row("telegram", (21,), "Telegram, against a fake: one linked chat, two commands, nothing stale, the token never "
        "leaks", ("tests/test_telegram.py",), est=22),
    Row("gmail", (22,), "Gmail intake, against a fake mailbox: read-only, starts from now, each message once",
        ("tests/test_gmail.py",), est=14),
    Row("site", (23,), "The hosted demo is the real dashboard plus one line and is current; Connections shows no "
        "secret", ("tests/test_site.py", "tests/test_connections.py"), est=14),
    Row("ledger", (4,), "An invoice enters the books once, and a bill is paid once, ever", ("tests/test_ledger.py",),
        est=9),
    Row("bank", (6,), "The bank pays only owner-registered payees; a lost reply plus a retry pays once",
        ("tests/test_bank.py",), est=8),
    Row("holds", (18,), "A hold always wins: a held bill's payments are cancelled and never released",
        ("tests/test_holds.py",), est=20),
    Row("mailbox", (9,), "Nothing can be emailed outside the sandbox", ("tests/test_mailbox.py",), est=4),
    Row("web", (17,), "Web checks never become instructions; a failed check is a skip, never a pass",
        ("tests/test_partners.py",), est=4),
    Row("orders", (19,), "A bill is matched only to an order it names", ("tests/test_corpus_lessons.py",), est=13),
    Row("canaries", (20,), "The Clerk can't repeat what it never saw: a canary in an invoice number never reaches it",
        ("tests/test_trap_lessons.py",), est=9),
    Row("chatcard", (24,), "A chat alert says only what the alert said", ("tests/test_chatcard.py",), est=2),
    Row("month", (), "A short simulated month with the oracle reader (a test double, no key)",
        ("tests/test_month.py",), extra=("tests/test_month_world.py", "tests/test_monthscore.py"),
        needs="countersign.month", est=60),
    Row("months", (), "The recorded months re-scored from their committed files: four with Claude, one in real time "
        "(its pacing too), and a sample of the 100 with an open model", ("tests/test_month_results.py",
        "tests/test_months100.py"), needs="countersign.monthscore", est=30),
)


# ---------------------------------------------------------------- the environment of a row's process

def child_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment a row's process gets: `base` (default: this process's), offline, with every key blanked."""
    env = dict(os.environ if base is None else base)
    for name in [*env, *BLANKED]:
        if name in BLANKED or _CREDENTIAL.search(name):
            env[name] = ""
    env["COUNTERSIGN_OFFLINE"] = "1"
    env["PYTEST_ADDOPTS"] = ""  # the row runs exactly the selection it shows, whatever this shell adds
    env["PYTHONIOENCODING"] = "utf-8"  # so its output reads the same on every platform
    return env


# ---------------------------------------------------------------- the traces row

def committed_traces(root: Path | None = None) -> list[Path]:
    """Every trace file in the repo's evidence folders (TRACE_GLOBS), sorted."""
    root = ROOT if root is None else root
    return sorted({p for pattern in TRACE_GLOBS for p in root.glob(pattern) if p.is_file()})


def check_traces(root: Path | None = None) -> tuple[bool, str, list[dict]]:
    """Verify every committed trace: (all good, one-line detail, one result per trace). No traces at all fails."""
    root = ROOT if root is None else root
    results = []
    for path in committed_traces(root):
        rel = path.relative_to(root).as_posix()
        try:
            r = verify(path)
            results.append({"path": rel, "ok": r.ok, "events": r.events, "head": r.head, "error": r.error})
        except Exception as e:  # unreadable, or not text: that trace fails, the others are still checked
            results.append({"path": rel, "ok": False, "events": 0, "head": None, "error": f"{type(e).__name__}: {e}"})
    if not results:
        return False, f"no trace found under {root} ({', '.join(TRACE_GLOBS)})", results
    bad = [r for r in results if not r["ok"]]
    if not bad:
        return True, f"{len(results)} of {len(results)} traces verify", results
    named = "; ".join(f"{r['path']}: {r['error']}" for r in bad[:3])
    more = f"; and {len(bad) - 3} more" if len(bad) > 3 else ""
    return False, f"{len(bad)} of {len(results)} traces fail: {named}{more}", results


# ---------------------------------------------------------------- CLAIMS.md and row selection

def claims_md(root: Path | None = None) -> dict[int, str]:
    """CLAIMS.md's numbered table rows: {claim number: the whole line}. Empty if the file can't be read."""
    try:
        text = ((ROOT if root is None else root) / "CLAIMS.md").read_text(encoding="utf-8")
    except OSError:
        return {}
    return {int(m.group(1)): line for line in text.splitlines() if (m := re.match(r"\|\s*(\d+)\s*\|", line))}


def row_claims(row: Row, table: Mapping[int, str]) -> tuple[int, ...]:
    """The claim numbers a row re-checks: its own list, or else every CLAIMS.md row that names one of its tests."""
    if row.claims:
        return row.claims
    files = {t.split("::")[0] for t in row.tests}
    return tuple(n for n, line in sorted(table.items()) if any(f in line for f in files))


def select_rows(only: list[str] | None, table: Mapping[int, str] | None = None) -> list[Row]:
    """The rows to run, in table order. `only` holds row ids or claim numbers, each item maybe comma-separated."""
    wanted = [w.strip().lower() for item in (only or []) for w in str(item).split(",") if w.strip()]
    if not wanted:
        return list(ROWS)
    table = claims_md() if table is None else table
    picked: set[str] = set()
    unknown = []
    for w in wanted:
        hits = {r.id for r in ROWS if w == r.id or (w.isdigit() and int(w) in row_claims(r, table))}
        if not hits:
            unknown.append(w)
        picked |= hits
    if unknown:
        raise ValueError(f"no row or claim {', '.join(unknown)} in the scorecard; "
                         f"the rows are: {', '.join(r.id for r in ROWS)}")
    return [r for r in ROWS if r.id in picked]


# ---------------------------------------------------------------- running one row

def row_command(row: Row) -> tuple[list[str], str]:
    """A test row's command: (what runs, how it is shown). Through uv when uv is on PATH, else this Python.

    No -q: pyproject.toml's addopts already adds one, and a second (-qq) drops pytest's "40 passed" line."""
    selection = [*row.tests, *(f for f in row.extra if (ROOT / f).exists())]
    uv = shutil.which("uv")
    if uv:
        return [uv, "run", "pytest", *selection], " ".join(["uv", "run", "pytest", *selection])
    return [sys.executable, "-m", "pytest", *selection], " ".join(["python", "-m", "pytest", *selection])


def _kill_tree(proc: subprocess.Popen) -> None:
    """Stop a row's process and everything it started (uv starts Python, and a test may start servers)."""
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # the row's process leads its own session (start_new_session)
        except (ProcessLookupError, PermissionError):
            pass
    try:
        proc.kill()
    except OSError:
        pass


def _drain(proc: subprocess.Popen) -> bytes:
    try:
        return proc.communicate(timeout=10)[0] or b""
    except subprocess.TimeoutExpired:  # something it started still holds the pipe open: give up on the rest
        return b""


def _text(raw: bytes) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", raw.decode("utf-8", "replace").replace("\r\n", "\n"))


def run_child(argv: list[str], timeout: float = ROW_TIMEOUT) -> tuple[int | None, str]:
    """Run one row's command in its own process, in the repo, with child_env().

    Returns (exit code, output with stdout and stderr together). The exit code is None when the command was
    still running after `timeout` seconds and was stopped. Ctrl+C stops the command's processes, then goes on up.
    On Windows the command shares this console, so Ctrl+C reaches it too; elsewhere it leads its own session,
    so that everything it started can be stopped together."""
    session = {} if os.name == "nt" else {"start_new_session": True}
    try:
        proc = subprocess.Popen(argv, cwd=ROOT, env=child_env(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, **session)
    except OSError as e:
        return 127, f"could not start {argv[0]}: {e}"
    try:
        out, _ = proc.communicate(timeout=timeout)
        return proc.returncode, _text(out or b"")
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        return None, _text(_drain(proc))
    except BaseException:
        _kill_tree(proc)
        _drain(proc)
        raise


_COUNTS = re.compile(r"\b\d+ (?:passed|failed|errors?|skipped|deselected|xfailed|xpassed)\b")


def pytest_detail(code: int | None, out: str, timeout: float = ROW_TIMEOUT) -> str:
    """One line from a pytest run's output: its counts ("40 passed"), plus the first failing tests if any."""
    if code is None:
        return f"stopped after {timeout:.0f} s, the time limit"
    counts = ""
    for line in reversed(out.splitlines()):
        found = _COUNTS.findall(line)
        if found and re.search(r"\bin \d+(?:\.\d+)?s\b", line):
            counts = ", ".join(found)
            break
    if code == 0:
        return counts or "passed"
    if code == 5:
        return "no tests ran: the selection matched nothing"
    failed = re.findall(r"^(?:FAILED|ERROR) (\S+)", out, re.MULTILINE)
    if failed:
        more = f" and {len(failed) - 3} more" if len(failed) > 3 else ""
        return f"{counts or f'exit code {code}'}: {', '.join(failed[:3])}{more}"
    lines = [line.strip().replace(f"{ROOT}{os.sep}", "") for line in out.splitlines() if line.strip()]
    said = next((line for line in lines if line.startswith("ERROR:")), lines[-1] if lines else "")
    return f"exit code {code}" + (f": {said[:200]}" if said else "")


def _not_built(row: Row) -> str | None:
    if not row.needs:
        return None
    try:
        missing = importlib.util.find_spec(row.needs) is None
    except (ImportError, ValueError):
        missing = True
    if missing:
        return f"{row.needs} is missing"
    for test in row.tests:
        if not (ROOT / test.split("::")[0]).exists():
            return f"{test.split('::')[0]} is missing"
    return None


def _shown_command(row: Row) -> str:
    return row_command(row)[1] if row.tests else "uv run countersign verify <trace>"


def _result(row: Row, claims: tuple[int, ...], ok: bool | None, seconds: float, detail: str, **more) -> dict:
    return {"id": row.id, "claim": ", ".join(map(str, claims)) or "-", "title": row.title,
            "result": {True: "PASS", False: "FAIL", None: "SKIP"}[ok], "ok": ok, "seconds": round(seconds, 1),
            "detail": detail, "command": _shown_command(row), **more}


def run_row(row: Row, claims: tuple[int, ...]) -> dict:
    """Run one row and return its result: {id, claim, title, result, ok, seconds, detail, command, ...}.
    `ok` is True (PASS), False (FAIL) or None (SKIP: not built). The traces row adds `traces` (one result per
    file); a failed test row adds `output` (the end of what pytest printed)."""
    t0 = time.perf_counter()
    if not row.tests:
        ok, detail, traces = check_traces()
        return _result(row, claims, ok, time.perf_counter() - t0, detail, traces=traces)
    missing = _not_built(row)
    if missing is not None:
        return _result(row, claims, None, 0.0, f"not built: {missing}")
    code, out = run_child(row_command(row)[0])
    more = {} if code == 0 else {"output": out[-4000:]}
    return _result(row, claims, code == 0, time.perf_counter() - t0, pytest_detail(code, out), **more)


# ---------------------------------------------------------------- the whole scorecard

def _duration(seconds: float) -> str:
    if seconds < 10:
        return f"{seconds:.1f} s"
    seconds = round(seconds)
    return f"{seconds} s" if seconds < 60 else f"{seconds // 60} min {seconds % 60} s"


def _live(r: dict) -> str:
    return f"{r['result']}  {r['id']:<9} claim {r['claim']:<11} {r['seconds']:6.1f} s  {r['title']} ({r['detail']})"


def _flush() -> None:
    try:
        sys.stdout.flush()
    except Exception:
        pass


def _cell(text: str, limit: int | None = None) -> str:
    text = " ".join(str(text).split())
    if limit and len(text) > limit:
        text = text[: limit - 3].rstrip() + "..."
    return text.replace("|", "\\|")


def markdown_table(rows: list[dict]) -> str:
    """The results as a Markdown table: row, claim, result, seconds, command."""
    lines = ["| Row | Claim | Result | Seconds | Command |", "|---|---|---|---|---|"]
    for r in rows:
        result = _cell(f"{r['result']}: {r['detail']}" if r["detail"] else r["result"], 200)
        lines.append(f"| `{r['id']}` {_cell(r['title'])} | {r['claim']} | {result} | {r['seconds']:.1f} "
                     f"| `{_cell(r['command'])}` |")
    return "\n".join(lines)


def _not_rerun(rows: list[dict], table: Mapping[int, str]) -> tuple[list[int], list[int]] | None:
    """After a full run, the CLAIMS.md claims no row re-ran: (those CLAIMS.md re-runs on a paid model, the others).
    None after a run of only some rows."""
    if {r["id"] for r in rows} != {r.id for r in ROWS}:
        return None
    ran = {int(n) for r in rows if r["ok"] is not None for n in r["claim"].split(", ") if n.isdigit()}
    left = sorted(set(table) - ran)
    paid = [n for n in left if re.search(r"--model (?:anthropic|openai)\b", table[n])]
    return paid, [n for n in left if n not in paid]


def _summary(rows: list[dict], table: Mapping[int, str]) -> list[str]:
    passed, failed, skipped = (sum(r["ok"] is v for r in rows) for v in (True, False, None))
    total = sum(r["seconds"] for r in rows)
    verdict = "SCORECARD PASSED" if not failed else "SCORECARD FAILED"
    lines = [f"{verdict}: {passed} passed, {failed} failed, {skipped} skipped, in {_duration(total)}."]
    if failed:
        lines.append("Failed: " + ", ".join(r["id"] for r in rows if r["ok"] is False)
                     + ". Re-run a row alone with the command in its line.")
    paid, other = _not_rerun(rows, table) or ([], [])
    if paid:
        lines.append(f"Not re-run here: claim{'s' if len(paid) > 1 else ''} {', '.join(map(str, paid))} "
                     "(CLAIMS.md re-runs them on a paid model).")
    if other:
        lines.append(f"Not re-run here: claim{'s' if len(other) > 1 else ''} {', '.join(map(str, other))} "
                     "(no row covers them, or their row was skipped).")
    return lines


def run_scorecard(only: list[str] | None = None, say: Callable[..., None] = print) -> list[dict]:
    """Run the scorecard (or only the rows `only` names: row ids or claim numbers) and return one dict per row:
    {id, claim, title, command, ok, result, seconds, detail}; the traces row adds `traces`, and a failed test row
    adds the end of its `output`. Prints a line per row as it finishes, then a Markdown table and a summary.
    Raises ValueError for an id or claim number no row has. Ctrl+C stops the running row, which fails, and
    the rows after it are not run."""
    table = claims_md()
    rows = select_rows(only, table)
    est = sum(r.est for r in rows if _not_built(r) is None)
    finish = time.strftime("%H:%M", time.localtime(time.time() + est))
    say(f"Countersign scorecard: {len(rows)} row{'s' if len(rows) != 1 else ''}, one at a time. Each test row runs "
        "in its own process with COUNTERSIGN_OFFLINE=1 and its key, token and password variables set to empty.")
    say(f"About {_duration(est)} on a laptop (until about {finish}).")
    _flush()
    results: list[dict] = []
    row, t0 = None, time.perf_counter()
    try:
        for row in rows:
            t0 = time.perf_counter()
            r = run_row(row, row_claims(row, table))
            results.append(r)
            say(_live(r))
            if r["ok"] is False and r.get("output"):
                say("\n".join("    " + line for line in r["output"].rstrip().splitlines()[-25:]))
            _flush()
    except KeyboardInterrupt:
        if row is not None and (not results or results[-1]["id"] != row.id):
            results.append(_result(row, row_claims(row, table), False, time.perf_counter() - t0,
                                   "interrupted (Ctrl+C)"))
            say(_live(results[-1]))
        say("Interrupted: the rows after this one were not run.")
    say("")
    say(markdown_table(results))
    say("")
    for line in _summary(results, table):
        say(line)
    _flush()
    return results


def report(rows: list[dict]) -> dict:
    """The --json report: the rows, the totals, and where they ran (commit, Python, platform)."""
    paid, other = _not_rerun(rows, claims_md()) or (None, None)
    return {
        "scorecard": "countersign",
        "ok": not any(r["ok"] is False for r in rows),
        "passed": sum(r["ok"] is True for r in rows),
        "failed": sum(r["ok"] is False for r in rows),
        "skipped": sum(r["ok"] is None for r in rows),
        "seconds": round(sum(r["seconds"] for r in rows), 1),
        "finished": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "git": git_info(ROOT),
        "python": platform.python_version(),
        "platform": platform.platform(),
        "child_env": "COUNTERSIGN_OFFLINE=1; BLANKED and every *API_KEY*, *TOKEN*, *SECRET*, *PASSWORD* variable "
                     "set to empty",
        "not_rerun_paid_model": paid,
        "not_rerun_other": other,
        "rows": rows,
    }


def _markdown_report(rep: dict) -> str:
    git = rep["git"]
    commit = (git.get("commit") or "unknown")[:12] + (" with uncommitted changes" if git.get("dirty") else "")
    return "\n".join([
        "# Countersign scorecard", "",
        f"Run {rep['finished']} on commit {commit}, Python {rep['python']}, {rep['platform']}. "
        "Each test row ran in its own process with COUNTERSIGN_OFFLINE=1 and its key, token and password "
        "variables set to empty.", "",
        markdown_table(rep["rows"]), "",
        *_summary(rep["rows"], claims_md()), "",
    ])


def cmd_scorecard(a: argparse.Namespace) -> int:
    table = claims_md()
    try:
        picked = select_rows(a.only, table)
    except ValueError as e:
        print(f"scorecard: {e}")
        return 2
    if a.list:
        for row in picked:
            claim = ", ".join(map(str, row_claims(row, table))) or "-"
            print(f"{row.id:<9} claim {claim:<11} {row.title}\n{'':<9} {_shown_command(row)}")
        return 0
    rep = report(run_scorecard(only=a.only))
    if a.json:
        path = Path(a.json)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rep, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"wrote {path}")
    if a.markdown:
        path = Path(a.markdown)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_markdown_report(rep), encoding="utf-8")
        print(f"wrote {path}")
    return 0 if rep["ok"] else 1


def register(sub) -> None:
    """Add `countersign scorecard` to the CLI. `sub` is what argparse's add_subparsers() returned.

    The command's function is set as `fn` (cli.main calls `a.fn(a)`); it returns 0 when no row failed,
    1 when any row failed, and 2 when --only names a row or claim the scorecard doesn't have."""
    p = sub.add_parser(
        "scorecard",
        help="re-check the claims in CLAIMS.md with one command: offline, no key, a few minutes; "
             "exits 1 if any row fails",
        description="Re-run the evidence behind each claim in CLAIMS.md, one row at a time, offline and with no "
                    "key, and print a pass/fail table with the command behind each row.",
    )
    p.add_argument("--only", action="append", metavar="IDS",
                   help="run only these rows: row ids or claim numbers, comma-separated (repeatable); see --list")
    p.add_argument("--list", action="store_true", help="list the rows and the command behind each, run nothing")
    p.add_argument("--json", metavar="PATH", help="also write the results to this JSON file")
    p.add_argument("--markdown", metavar="PATH", help="also write the results table to this Markdown file")
    p.set_defaults(fn=cmd_scorecard)


def main(argv: list[str] | None = None) -> int:
    """`python -m countersign.scorecard [--only IDS] [--list] [--json PATH] [--markdown PATH]`."""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(prog="countersign")
    register(p.add_subparsers(dest="cmd", required=True))
    a = p.parse_args(["scorecard", *(sys.argv[1:] if argv is None else argv)])
    return a.fn(a)


if __name__ == "__main__":
    raise SystemExit(main())
