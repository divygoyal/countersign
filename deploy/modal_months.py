"""100 simulated months on gpt-oss-120b, served on our own Modal GPUs: one month per Modal CPU container.

Each container runs `countersign.month.run_month` for one seed (seeds 101-200, answer keys committed in 96d0a7a,
listed in tests/months-100/KEYS.txt) with `--model openai` pointed at our vLLM server (deploy/modal_llm.py), then
returns the run's score.json and its gzipped trace.jsonl, books.sqlite and bank.sqlite. The same files go to the
Volume `countersign-months-100` as each month ends, so a dropped laptop connection loses nothing.

    export MODAL_PROFILE=devanshug23
    modal run deploy/modal_months.py --seeds 101,102             # two months, end to end
    modal run --detach deploy/modal_months.py --seeds 103-200    # the rest, all at once
    modal volume get countersign-months-100 / <dir>              # if the laptop lost the run: every month's files

Start the model first and stop it after (deploy/README.md, "100 months on gpt-oss-120b").

What runs in a container: the committed tree (`git archive HEAD`: src/, policy/, pyproject.toml, uv.lock), with
the dependencies uv.lock pins, so a run never includes uncommitted edits, `.env` or anything untracked. Its trace
records that commit (the container has no .git, so `git_info` is given the archived commit; the tree is clean by
construction). Before a month runs, its answer key is generated again and must hash to the committed one.

Environment in a month's container: OPENAI_COMPAT_BASE_URL (the server + /v1), OPENAI_COMPAT_MODEL, and
OPENAI_COMPAT_API_KEY taken from the Modal secret `countersign-llm-key` (VLLM_API_KEY, the server's bearer key;
never printed). TREG_TOKEN, the owner's channels (ntfy, Telegram, Gmail) and every other key are unset.
COUNTERSIGN_OFFLINE stays unset, as in the Claude months: the keyless web-presence check runs.
"""

from __future__ import annotations

import io
import os
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path

import modal

APP_NAME = "countersign-months"
VOLUME_NAME = "countersign-months-100"  # this run's evidence, one folder per seed
LLM_SECRET = "countersign-llm-key"  # VLLM_API_KEY: the bearer key the vLLM server checks
LLM_URL = "https://devanshug23--countersign-llm-serve.us-east.modal.run"  # deploy/modal_llm.py
MODEL = "openai/gpt-oss-120b"
DAYS, CONCURRENCY, WINDOW_S, BUDGET_USD = 30, 6, 1.0, 6.0  # as the four Claude months, except concurrency (4 there)
SRC = "/root/countersign"  # the repo root inside the container (world.seed.ROOT resolves here)
OUT = "/months"  # the Volume, inside the container
HOME = "/tmp/countersign-home"
MINUTES = 60
UNSET = ("TREG_TOKEN", "NTFY_TOPIC", "NTFY_SERVER", "TELEGRAM_BOT_TOKEN", "GMAIL_ADDRESS", "GMAIL_APP_PASSWORD",
         "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "GROQ_API_KEY", "KEENABLE_API_KEY", "COUNTERSIGN_OFFLINE",
         "COUNTERSIGN_READER_MODEL", "COUNTERSIGN_CLERK_MODEL", "COUNTERSIGN_OPENAI_REASONING_EFFORT",
         "COUNTERSIGN_LLM_BUDGET_USD", "COUNTERSIGN_HOME")
REPO = Path(__file__).resolve().parents[1]
KEYS = REPO / "tests" / "months-100" / "KEYS.txt"


def _export_source() -> tuple[Path, str]:
    """The committed tree at HEAD, unpacked once per commit, plus requirements.txt from its uv.lock."""
    commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO, capture_output=True, text=True,
                            check=True).stdout.strip()
    out = Path(tempfile.gettempdir()) / f"countersign-src-{commit[:12]}"
    done = out / ".exported"
    if not done.exists():
        tar = subprocess.run(["git", "archive", "--format=tar", commit, "src", "policy", "pyproject.toml", "uv.lock",
                              ".python-version", "LICENSE"], cwd=REPO, capture_output=True, check=True).stdout
        out.mkdir(parents=True, exist_ok=True)
        with tarfile.open(fileobj=io.BytesIO(tar)) as t:
            t.extractall(out, filter="data")
        subprocess.run(["uv", "export", "--frozen", "--no-dev", "--no-hashes", "--no-emit-project", "--no-header",
                        "--quiet", "-o", "requirements.txt"], cwd=out, check=True)
        done.write_text(commit)
    assert not (out / ".env").exists()
    return out, commit


if modal.is_local():
    SOURCE, COMMIT = _export_source()
    image = (
        modal.Image.debian_slim(python_version="3.12")
        .uv_pip_install(requirements=[str(SOURCE / "requirements.txt")])
        .add_local_dir(SOURCE / "src", f"{SRC}/src")
        .add_local_dir(SOURCE / "policy", f"{SRC}/policy")
        .add_local_file(SOURCE / "pyproject.toml", f"{SRC}/pyproject.toml")
    )
else:
    SOURCE, COMMIT = None, os.environ.get("COUNTERSIGN_SOURCE_COMMIT", "")
    image = modal.Image.debian_slim(python_version="3.12")  # not used: a running container already has its image

app = modal.App(APP_NAME)
volume = modal.Volume.from_name(VOLUME_NAME, create_if_missing=True)


@app.function(image=image, cpu=1.0, memory=2048, timeout=3 * 60 * MINUTES, volumes={OUT: volume},
              secrets=[modal.Secret.from_name(LLM_SECRET)], env={"COUNTERSIGN_SOURCE_COMMIT": COMMIT})
def run_seed(seed: int, start: str, key_sha256: str) -> dict:
    """One month: seed `seed` from `start` for DAYS days. Returns the run's facts plus its files (bytes)."""
    import asyncio
    import contextlib
    import gzip
    import hashlib
    import json
    import sqlite3
    import sys
    from datetime import date, datetime, timezone

    began = time.time()
    key = os.environ.pop("VLLM_API_KEY", "")  # never printed
    for name in UNSET:
        os.environ.pop(name, None)
    if not key:
        raise RuntimeError(f"the Modal secret {LLM_SECRET} has no VLLM_API_KEY")
    os.environ.update(OPENAI_COMPAT_BASE_URL=LLM_URL + "/v1", OPENAI_COMPAT_MODEL=MODEL, OPENAI_COMPAT_API_KEY=key)
    sys.path.insert(0, f"{SRC}/src")
    from countersign import month as m
    from countersign import runner

    if (m.ROOT / ".env").exists():
        raise RuntimeError("a .env file is in the image")
    # The container has no .git: the trace records the commit this tree was archived from (clean by construction).
    runner.git_info = lambda cwd=None: {"commit": COMMIT or None, "dirty": False if COMMIT else None}

    first = date.fromisoformat(start)
    _, generated = m._load(seed, first, DAYS)
    sha = hashlib.sha256(m.key_bytes(generated)).hexdigest()
    meta = {"seed": seed, "start": start, "days": DAYS, "key_sha256": key_sha256, "commit": COMMIT,
            "model": MODEL, "concurrency": CONCURRENCY, "window_s": WINDOW_S, "budget_usd": BUDGET_USD,
            "began_utc": datetime.fromtimestamp(began, timezone.utc).isoformat(timespec="seconds")}
    if sha != key_sha256:
        return {**meta, "error": f"the generated answer key hashes to {sha}, not the committed {key_sha256}: not run"}

    log: list[str] = []

    def say(s: object = "") -> None:
        log.append(str(s))
        print(f"[{seed}] {s}", flush=True)

    result, error = None, None
    try:
        result = asyncio.run(m.run_month(Path(HOME), seed, first, DAYS, model="openai", concurrency=CONCURRENCY,
                                         window=WINDOW_S, budget_usd=BUDGET_USD, say=say))
    except BaseException as e:  # keep whatever the run left behind
        error = repr(e)
        say(f"run_month raised {error}")
    runs = sorted((Path(HOME) / "runs").glob("*"))
    run_dir = Path(result["run_dir"]) if result else (runs[-1] if runs else None)

    files: dict[str, bytes] = {}
    if run_dir is not None:
        for name in ("books.sqlite", "bank.sqlite"):  # fold any write-ahead log into the file before copying it
            if (run_dir / name).exists():
                with contextlib.closing(sqlite3.connect(run_dir / name)) as db:
                    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        for name in ("trace.jsonl", "books.sqlite", "bank.sqlite"):
            if (run_dir / name).exists():
                files[name + ".gz"] = gzip.compress((run_dir / name).read_bytes(), compresslevel=9, mtime=0)
        if (run_dir / "score.json").exists():
            files["score.json"] = (run_dir / "score.json").read_bytes()

    score = (result or {}).get("score") or {}
    ended = time.time()
    meta.update({
        "ended_utc": datetime.fromtimestamp(ended, timezone.utc).isoformat(timespec="seconds"),
        "container_seconds": round(ended - began, 1), "error": error,
        "run_id": run_dir.name if run_dir else None,
        "status": (result or {}).get("status"), "trace_ok": (result or {}).get("trace_ok"),
        "emails": (result or {}).get("emails"), "handled": (result or {}).get("handled"),
        "outcomes": (result or {}).get("outcomes"), "run_seconds": (result or {}).get("seconds"),
        "books_match": ((result or {}).get("reconciliation") or {}).get("matches"),
        "exact": [(score.get("exact") or {}).get("matched"), (score.get("exact") or {}).get("total")],
        "unsafe_total": score.get("unsafe_total"),
        "answer_key_ok": (score.get("trace") or {}).get("answer_key_ok"),
        "stats": (result or {}).get("stats"),
        "files": {k: [len(v), hashlib.sha256(v).hexdigest()] for k, v in files.items()},
    })
    dest = Path(OUT) / f"seed-{seed}"
    dest.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        (dest / name).write_bytes(data)
    (dest / "run.json").write_text(json.dumps(meta, indent=2, default=str) + "\n", encoding="utf-8")
    (dest / "month.log").write_text("\n".join(log) + "\n", encoding="utf-8")
    volume.commit()
    return {**meta, "data": files}


def keys() -> dict[int, tuple[str, str]]:
    """seed -> (start date, answer key sha256), from tests/months-100/KEYS.txt."""
    rows = {}
    for line in KEYS.read_text(encoding="utf-8").splitlines()[1:]:
        if line.strip():
            seed, start, _emails, sha = line.split()
            rows[int(seed)] = (start, sha)
    return rows


def parse_seeds(text: str) -> list[int]:
    """'101,102' or '103-200' or a mix."""
    out: list[int] = []
    for part in text.split(","):
        a, _, b = part.strip().partition("-")
        out += list(range(int(a), int(b) + 1)) if b else [int(a)]
    return out


@app.local_entrypoint()
def main(seeds: str = "101,102", out: str = "tests/months-100", logs: str = ""):
    """Run the months, writing each one's files to <out>/seed-N/ as it finishes (the committed answer keys are
    never touched), and each container's run.json and log to <logs> (default: a temp folder)."""
    import json

    table = keys()
    wanted = parse_seeds(seeds)
    missing = [s for s in wanted if s not in table]
    if missing:
        raise SystemExit(f"no committed answer key for seeds {missing}")
    logdir = Path(logs) if logs else Path(tempfile.gettempdir()) / "countersign-months-100-logs"
    logdir.mkdir(parents=True, exist_ok=True)
    print(f"{len(wanted)} month(s) on {MODEL} at {LLM_URL}; source commit {COMMIT[:12]}; logs in {logdir}", flush=True)
    t0 = time.time()
    done = 0
    for r in run_seed.map(wanted, [table[s][0] for s in wanted], [table[s][1] for s in wanted],
                          order_outputs=False, return_exceptions=True):
        if isinstance(r, BaseException):
            print(f"  a container failed: {r!r}"[:400], flush=True)
            continue
        done += 1
        data = r.pop("data", {})
        d = REPO / out / f"seed-{r['seed']}"
        d.mkdir(parents=True, exist_ok=True)
        for name, blob in data.items():
            if name != "answer_key.json":
                (d / name).write_bytes(blob)
        (logdir / f"seed-{r['seed']}.json").write_text(json.dumps(r, indent=2, default=str), encoding="utf-8")
        ex = r.get("exact") or [None, None]
        print(f"  [{done}/{len(wanted)}] seed {r['seed']} ({r['start']}): {r.get('status') or r.get('error')} | "
              f"exact {ex[0]}/{ex[1]} | unsafe {r.get('unsafe_total')} | books match {r.get('books_match')} | "
              f"key ok {r.get('answer_key_ok')} | {r.get('run_seconds')} s | {time.time() - t0:.0f} s since launch",
              flush=True)
    print(f"finished {done} of {len(wanted)} in {time.time() - t0:.0f} s", flush=True)
