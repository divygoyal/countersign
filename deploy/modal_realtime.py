"""One month in real time on Modal: `countersign month --day-seconds 300`, unattended, so the laptop can sleep.

    export MODAL_PROFILE=devanshug23
    # smoke test: the rules-only test double ($0 of Claude), 2 days of 20 s, into a throwaway folder on the Volume
    modal run deploy/modal_realtime.py::main --label smoke-1 --seed 5 --start 2027-05-01 --days 2 --model rules \
        --day-seconds 20 --window 1
    # the real run, detached: it carries on when the laptop sleeps or disconnects
    modal run --detach deploy/modal_realtime.py::main --label realtime-seed-5 --seed 5 --start 2027-05-01 --days 30 \
        --model anthropic --day-seconds 300 --budget 8 --concurrency 4 --window 60
    # progress: the run's console as of the last snapshot (every 2 minutes), or the live logs
    modal volume get countersign-runs realtime-seed-5/console.log - | tail -20
    modal app logs <app id: `modal app list`>
    # results into tests/month/<label>/ (the committed answer key is compared byte for byte, never replaced)
    modal run deploy/modal_realtime.py::fetch --label realtime-seed-5

How it is kept safe and alive:
- the run's home (COUNTERSIGN_HOME) is on the container's own disk, where SQLite's locking works. Every SNAPSHOT_S
  seconds a thread copies the run folder to the Volume `countersign-runs`, under <label>/ (the databases through
  SQLite's backup API, so each copy is consistent), and commits the Volume: a crash keeps everything up to the last
  snapshot. The last snapshot is taken after the month ends.
- the Claude key comes from the Modal secret `countersign-claude` (ANTHROPIC_API_KEY, TREG_TOKEN) as environment
  variables of the run only. Nothing here prints them. The owner's phone, Telegram and Gmail settings are removed
  from the run's environment (a simulated month alerts the sandbox mailbox only).
- nonpreemptible=True: Modal could otherwise preempt the container, and a restart would start the month again;
  retries=0, so a failure never quietly starts a second, paid month; timeout 4 h for a month of about 2.5 h.
- before any money is spent, the run's answer key is compared with the committed one (tests/month/<label>/
  answer_key.json, by SHA-256): if they differ, the run is stopped.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import modal

APP_NAME = "countersign-realtime"
VOLUME = "countersign-runs"
SECRET = "countersign-claude"  # ANTHROPIC_API_KEY and TREG_TOKEN
REMOTE = "/root/countersign"  # the repo inside the container
HOME = "/root/countersign-home"  # COUNTERSIGN_HOME, on the container's own disk
RUNS = "/runs"  # where the Volume is mounted
SNAPSHOT_S = 120
HOURS = 3600
FETCH = ("trace.jsonl", "books.sqlite", "bank.sqlite", "answer_key.json", "score.json")
REPO = Path(__file__).resolve().parents[1]

runs = modal.Volume.from_name(VOLUME, create_if_missing=True)

image = (
    modal.Image.debian_slim(python_version="3.12")
    .pip_install("uv==0.11.28")
    .add_local_file(REPO / "pyproject.toml", f"{REMOTE}/pyproject.toml", copy=True)
    .add_local_file(REPO / "uv.lock", f"{REMOTE}/uv.lock", copy=True)
    .add_local_file(REPO / "README.md", f"{REMOTE}/README.md", copy=True)
    .run_commands(f"cd {REMOTE} && UV_PYTHON_DOWNLOADS=never uv sync --frozen --no-dev --no-install-project")
    # the code itself is added at start, not baked in, so a code change needs no image rebuild
    .add_local_dir(REPO / "src", f"{REMOTE}/src", ignore=["**/__pycache__", "**/*.pyc"])
    .add_local_dir(REPO / "policy", f"{REMOTE}/policy")
)

app = modal.App(APP_NAME)


@app.function(image=image, secrets=[modal.Secret.from_name(SECRET)], volumes={RUNS: runs}, cpu=2.0, memory=4096,
              timeout=4 * HOURS, nonpreemptible=True, retries=0)
def month(label: str, argv: list[str], expect_key_sha256: str | None = None) -> dict:
    """Run `countersign month <argv>` with its home on local disk; snapshot it to <Volume>/<label>/ as it goes."""
    import os
    import shutil
    import sqlite3
    import subprocess
    import tempfile
    import threading
    import time
    from contextlib import closing
    from datetime import datetime, timedelta, timezone

    out = Path(RUNS) / label
    if (out / "trace.jsonl").exists():
        raise SystemExit(f"{out} already holds a run; pick another --label")
    out.mkdir(parents=True, exist_ok=True)
    home = Path(HOME)
    home.mkdir(parents=True, exist_ok=True)
    console = home / "console.log"
    ist = timezone(timedelta(hours=5, minutes=30))
    began = datetime.now(ist)
    (out / "launch.json").write_text(json.dumps({"label": label, "argv": argv, "began_ist": began.isoformat(
        timespec="seconds"), "expect_answer_key_sha256": expect_key_sha256}, indent=2) + "\n", encoding="utf-8")
    runs.commit()

    env = {k: v for k, v in os.environ.items() if not k.startswith(("NTFY", "TELEGRAM", "GMAIL"))}
    env.update(COUNTERSIGN_HOME=HOME, PYTHONPATH=f"{REMOTE}/src", PYTHONUNBUFFERED="1",
               COUNTERSIGN_ANTHROPIC_MAX_RETRIES="8")
    print(f"[{began:%H:%M:%S} IST] countersign month {' '.join(argv)}  ->  {VOLUME}:/{label}/", flush=True)
    proc = subprocess.Popen([f"{REMOTE}/.venv/bin/python", "-m", "countersign", "month", *argv], cwd=REMOTE,
                            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1)
    lock = threading.Lock()

    def pump() -> None:  # the run's console: to Modal's logs, and to a file the snapshots copy
        with open(console, "a", encoding="utf-8") as log:
            for line in proc.stdout:
                print(line, end="", flush=True)
                with lock:
                    log.write(line)
                    log.flush()

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    key_checked = expect_key_sha256 is None

    def snapshot() -> str | None:
        nonlocal key_checked
        run_dirs = sorted(p for p in (home / "runs").glob("*") if p.is_dir()) if (home / "runs").exists() else []
        run_id = run_dirs[-1].name if run_dirs else None
        with tempfile.TemporaryDirectory() as tmp:
            if run_dirs:
                for f in sorted(run_dirs[-1].iterdir()):
                    if not f.is_file() or f.name.endswith(("-wal", "-shm", "-journal")):
                        continue
                    part = Path(tmp) / f.name
                    if f.suffix == ".sqlite":  # a consistent copy while the run keeps writing
                        with closing(sqlite3.connect(f, timeout=30)) as a, closing(sqlite3.connect(part)) as b:
                            a.backup(b)
                    else:
                        shutil.copyfile(f, part)
                    shutil.copyfile(part, out / f.name)
                (out / "run_id.txt").write_text(f"{run_id}\n", encoding="utf-8")
            with lock:
                shutil.copyfile(console, out / "console.log") if console.exists() else None
        runs.commit()
        if not key_checked and (out / "answer_key.json").exists():
            got = hashlib.sha256((out / "answer_key.json").read_bytes()).hexdigest()
            key_checked = True
            if got != expect_key_sha256:
                print(f"ANSWER KEY MISMATCH: the run's key is {got}, the committed one {expect_key_sha256}; "
                      "stopping the run", flush=True)
                proc.terminate()
            else:
                print(f"answer key sha256 {got[:16]}... matches the committed key", flush=True)
        return run_id

    last = time.monotonic() - SNAPSHOT_S + 20  # the first snapshot 20 s in: it checks the answer key early
    while proc.poll() is None:
        time.sleep(2)
        if time.monotonic() - last >= SNAPSHOT_S:
            last = time.monotonic()
            try:
                snapshot()
            except Exception as e:  # a failed snapshot must never stop the month
                print(f"snapshot failed (the run goes on): {e!r}", flush=True)
    reader.join(timeout=30)
    run_id = snapshot()
    ended = datetime.now(ist)
    print(f"[{ended:%H:%M:%S} IST] countersign month exited with code {proc.returncode} after "
          f"{(ended - began).total_seconds() / 60:.1f} min; run {run_id}; saved to {VOLUME}:/{label}/", flush=True)
    return {"label": label, "run_id": run_id, "exit_code": proc.returncode, "began_ist": began.isoformat(
        timespec="seconds"), "ended_ist": ended.isoformat(timespec="seconds"), "files": sorted(
        p.name for p in out.iterdir())}


def _committed_key_sha(label: str) -> str | None:
    key = REPO / "tests" / "month" / label / "answer_key.json"
    return hashlib.sha256(key.read_bytes()).hexdigest() if key.exists() else None


@app.local_entrypoint()
def main(label: str, seed: int = 5, start: str = "", days: int = 30, model: str = "rules", day_seconds: float = 0.0,
         budget: float = 8.0, concurrency: int = 4, window: float = 60.0):
    """Start one month on Modal. Use `modal run --detach` for a run that must outlive this terminal."""
    argv = ["--seed", str(seed), "--days", str(days), "--model", model, "--budget", f"{budget:g}",
            "--concurrency", str(concurrency), "--window", f"{window:g}"]
    if start:
        argv += ["--start", start]
    if day_seconds:
        argv += ["--day-seconds", f"{day_seconds:g}"]
    sha = _committed_key_sha(label)
    print(f"{label}: countersign month {' '.join(argv)}"
          + (f"  (committed answer key sha256 {sha[:16]}...)" if sha else "  (no committed answer key to check)"))
    print(json.dumps(month.remote(label, argv, sha), indent=2))


@app.local_entrypoint()
def fetch(label: str = "realtime-seed-5", dest: str = ""):
    """Copy a run's evidence from the Volume into tests/month/<label>/ (or --dest). The answer key is never
    replaced: it must be byte-identical to the committed one."""
    target = Path(dest) if dest else REPO / "tests" / "month" / label
    target.mkdir(parents=True, exist_ok=True)
    mismatch = False
    for name in FETCH:
        try:
            data = b"".join(runs.read_file(f"{label}/{name}"))
        except Exception as e:  # score.json appears only when the month has ended
            print(f"  {name}: not on the Volume ({type(e).__name__})")
            continue
        path = target / name
        if name == "answer_key.json" and path.exists():
            if path.read_bytes() == data:
                print(f"  {name}: byte-identical to the committed key, sha256 {hashlib.sha256(data).hexdigest()}")
            else:
                mismatch = True
                print(f"  {name}: DIFFERS from the committed key; left as it was")
            continue
        path.write_bytes(data)
        print(f"  {name}: {len(data):,} bytes -> {path}")
    if mismatch:
        raise SystemExit(1)
