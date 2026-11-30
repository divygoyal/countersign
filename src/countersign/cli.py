"""Command line: `countersign <command>` (or `python -m countersign <command>`)."""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path


def home() -> Path:
    """Where runs keep their state (git-ignored). Override with COUNTERSIGN_HOME."""
    return Path(os.environ.get("COUNTERSIGN_HOME", ".countersign")).resolve()


def cmd_verify(a: argparse.Namespace) -> int:
    from .trace import verify

    r = verify(Path(a.trace), head=a.head)
    if r.ok:
        print(f"OK      {r.events} events, hash chain intact, ends with run.end, head {r.head[:16]}"
              + ("  (matches the head you kept)" if a.head else ""))
        return 0
    print(f"BROKEN  {r.error}")
    return 1


def cmd_stop(a: argparse.Namespace) -> int:
    from .control import ControlPlane

    st = ControlPlane(home()).kill(a.reason, "cli")
    print(f"KILL SWITCH FIRED ({time.strftime('%H:%M:%S', time.localtime(st.at))}): {st.reason}")
    print("Running agents cancel in-flight calls and void pending transfers within 0.1 s.")
    print("Nothing runs again until a human runs: countersign rearm")
    return 0


def cmd_rearm(a: argparse.Namespace) -> int:
    from .control import ControlPlane

    ControlPlane(home()).rearm("cli")
    print("Re-armed. The agent may run again.")
    return 0


def cmd_status(a: argparse.Namespace) -> int:
    from .control import ControlPlane

    st = ControlPlane(home()).read()
    print(f"kill switch: {st.state.upper()}" + (f" ({st.reason}, by {st.by})" if st.state == "killed" else ""))
    return 0


def cmd_demo(a: argparse.Namespace) -> int:
    import asyncio

    from .runner import run_demo

    try:
        result = asyncio.run(run_demo(home(), model=a.model, replay=a.replay, window=a.window,
                                      fail_rate=a.fail_rate, drop_rate=a.drop_rate, dashboard=not a.no_dashboard,
                                      hold=a.hold, open_browser=a.open, start_delay=a.start_delay,
                                      wait_for_telegram=a.wait_for_telegram))
    except KeyboardInterrupt:
        return 0
    return 0 if result["trace_ok"] else 1


def cmd_serve(a: argparse.Namespace) -> int:
    import asyncio

    from .runner import run_serve

    try:
        asyncio.run(run_serve(home(), model=a.model, window=a.window, payrun_every=a.payrun_every, open_browser=a.open,
                              run_for=getattr(a, "for"), wait_for_telegram=a.wait_for_telegram))
    except KeyboardInterrupt:
        print("stopped")
    return 0


def cmd_doctor(a: argparse.Namespace) -> int:
    """A 10-second check of everything a first run needs. Never prints a key's value."""
    import platform
    import socket

    from dotenv import load_dotenv

    from .control import ControlPlane
    from .world.seed import ROOT

    load_dotenv(ROOT / ".env")
    ok = True

    def line(good: bool, what: str, hint: str = "") -> None:
        nonlocal ok
        ok &= good or hint.startswith("optional")
        print(f"  [{'ok' if good else '--'}] {what}" + (f"   ({hint})" if hint and not good else ""))

    print(f"countersign doctor  |  {platform.system()} {platform.release()}")
    line(sys.version_info >= (3, 11), f"Python {platform.python_version()}", "needs 3.11+ (uv installs it for you)")
    for mod in ("cedarpy", "pdfplumber", "aiosmtpd", "fastapi", "anthropic", "openai", "schwifty"):
        try:
            __import__(mod)
            line(True, f"{mod} installed")
        except ImportError as e:
            from .envcheck import why_not_importable

            line(False, *why_not_importable(mod, e))
    with socket.socket() as s:
        free = s.connect_ex(("127.0.0.1", 8100)) != 0
    line(free, "port 8100 free for the dashboard", "optional: another free port is used automatically")
    st = ControlPlane(home()).read()
    line(st.state == "armed", f"kill switch {st.state}", "run: countersign rearm")
    keys = {k: bool(os.environ.get(k)) for k in ("ANTHROPIC_API_KEY", "GROQ_API_KEY", "OPENAI_COMPAT_BASE_URL",
                                                 "KEENABLE_API_KEY", "NTFY_TOPIC")}
    for k, present in keys.items():
        line(present, f"{k} set", "optional")
    mode = "anthropic" if keys["ANTHROPIC_API_KEY"] else ("openai" if keys["GROQ_API_KEY"] or
                                                          keys["OPENAI_COMPAT_BASE_URL"] else "rules")
    print(f"\n  `countersign demo` will run with --model {mode}"
          + ("  (no key: rules-only, still the full run)" if mode == "rules" else ""))
    return 0 if ok else 1


def cmd_site(a: argparse.Namespace) -> int:
    """Write the hosted copy of the dashboard: the recorded night, playable with no agent and no server."""
    from .site import build

    for path in build(Path(a.out)):
        print(f"wrote {path}")
    return 0


def cmd_dashboard(a: argparse.Namespace) -> int:
    """Replay a recorded trace in the live dashboard: no agent, no keys, no network."""
    import asyncio

    from .control import ControlPlane
    from .dashboard.app import Hub, replay_into
    from .runner import start_dashboard

    async def go() -> None:
        hub = Hub()
        server, task, url = await start_dashboard(hub, ControlPlane(home()))
        print(f"Replaying {a.trace} at {a.speed}x on {url}  (Ctrl+C to quit)")
        if a.open:
            import webbrowser
            webbrowser.open(url)
        await asyncio.sleep(a.start_delay)
        await replay_into(hub, Path(a.trace), a.speed)
        await task

    try:
        asyncio.run(go())
    except KeyboardInterrupt:
        pass
    return 0


def cmd_trap_pack(a: argparse.Namespace) -> int:
    import asyncio

    from .trappack import run_trap_pack
    from .world.seed import ROOT

    out = ROOT / "tests" / "trap-pack" if a.write else None
    s = asyncio.run(run_trap_pack(home(), model=a.model, replay=a.replay,
                                  zip_path=Path(a.zip) if a.zip else None, write_to=out))
    return 0 if s["trace_ok"] else 1


def cmd_eval(a: argparse.Namespace) -> int:
    import asyncio

    from .eval.run import run_eval
    from .world.seed import ROOT

    s = asyncio.run(run_eval(home(), model=a.model, families=a.families, limit=a.limit, concurrency=a.concurrency,
                             out=ROOT / "tests" / "eval" if a.write else None, budget_usd=a.budget_usd))
    return 0 if s["traces_ok"] else 1


def cmd_killbench(a: argparse.Namespace) -> int:
    import asyncio

    from .killbench import run_killbench
    from .world.seed import ROOT

    s = asyncio.run(run_killbench(home(), presses=a.presses, seed=a.seed, window=a.window,
                                  out=ROOT / "tests" / "kill-switch" if a.write else None))
    return 0 if s["traces_ok"] and not s["money_moved_after_stop"] and not s["left_pending"] else 1


def cmd_approve(a: argparse.Namespace) -> int:
    """Approve one payment, byte for byte: the code must match the instruction you were shown."""
    from .gate.gate import Gate
    from .payrun import approve
    from .runtime import Runtime
    from .services.ledger import Ledger
    from .world.seed import build_world

    runs = sorted((home() / "runs").glob("*"))
    run_dir = Path(a.run) if a.run else (runs[-1] if runs else None)
    if not run_dir:
        print("No runs yet.")
        return 1
    world = build_world()
    ledger = Ledger(run_dir / "books.sqlite", world.rules)

    class _T:  # approvals are logged to a side file; the run's own trace is closed and sealed
        def emit(self, kind, **data):
            import json
            with open(run_dir / "approvals.jsonl", "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"kind": kind, "ts": time.time(), **data}, default=str) + "\n")

    rt = Runtime(world.rules, ledger, Gate(), None, None, _T(), None, None, today=None, smtp_port=0)  # type: ignore[arg-type]
    try:
        p = approve(rt, a.payment_id, a.code, by=a.by)
    except ValueError as e:
        print(f"NOT APPROVED: {e}")
        return 1
    print(f"Approved {p.id}: it will be released in the next pay run.")
    return 0


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    from dotenv import load_dotenv

    from .world.seed import ROOT

    # Before any command runs: `eval` builds its model client before the sandbox
    # starts, and it used to get no key (and `auto` quietly fell back to rules).
    load_dotenv(ROOT / ".env")
    p = argparse.ArgumentParser(
        prog="countersign",
        description="Countersign: an unattended accounts-payable agent you can leave alone with the bank account.",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("demo", help="run the demo, unattended: 9 supplier emails, the pay run, the morning report")
    d.add_argument("--model", default="auto", choices=["auto", "anthropic", "openai", "groq", "rules", "replay"],
                   help="auto = Anthropic if ANTHROPIC_API_KEY is set, else Groq if GROQ_API_KEY, else rules-only")
    d.add_argument("--replay", help="trace to replay with --model replay (no key needed)")
    d.add_argument("--window", type=float, default=15, help="settlement window in seconds (STOP voids until then)")
    d.add_argument("--fail-rate", type=float, default=0.0, help="chaos: share of bank calls answered 503")
    d.add_argument("--drop-rate", type=float, default=0.0, help="chaos: share of bank replies lost after the work")
    d.add_argument("--no-dashboard", action="store_true", help="don't start the live dashboard")
    d.add_argument("--hold", action="store_true", help="keep the dashboard up after the run (Ctrl+C to quit)")
    d.add_argument("--open", action="store_true", help="open the dashboard in your browser")
    d.add_argument("--start-delay", type=float, default=0, help="seconds to wait before the first email (for recording)")
    d.add_argument("--wait-for-telegram", type=float, default=0, metavar="SECONDS",
                   help="print the one-time Telegram link and wait this long for you to press Start, before the first email")
    d.set_defaults(fn=cmd_demo)

    sv = sub.add_parser("serve", help="always-on: watch the inbox, scheduled pay runs, 'Attack it yourself' on the dashboard")
    sv.add_argument("--model", default="auto", choices=["auto", "anthropic", "openai", "groq", "rules"])
    sv.add_argument("--window", type=float, default=30, help="settlement window in seconds")
    sv.add_argument("--payrun-every", type=float, default=120, help="seconds between pay runs (stand-in for Friday 02:00)")
    sv.add_argument("--open", action="store_true")
    sv.add_argument("--for", type=float, default=None, metavar="SECONDS", help="stop cleanly after this long (default: run until Ctrl+C)")
    sv.add_argument("--wait-for-telegram", type=float, default=0, metavar="SECONDS",
                    help="print the one-time Telegram link and wait this long for you to press Start")
    sv.set_defaults(fn=cmd_serve)

    dr = sub.add_parser("doctor", help="check that this machine is ready for a first run (never prints a key)")
    dr.set_defaults(fn=cmd_doctor)

    si = sub.add_parser("site", help="write the hosted copy of the dashboard (docs/demo): the recorded run, no agent needed")
    si.add_argument("--out", default="docs")
    si.set_defaults(fn=cmd_site)

    db = sub.add_parser("dashboard", help="replay a recorded trace in the live dashboard (no agent, no keys)")
    db.add_argument("trace")
    db.add_argument("--speed", type=float, default=1.0)
    db.add_argument("--open", action="store_true")
    db.add_argument("--start-delay", type=float, default=0)
    db.set_defaults(fn=cmd_dashboard)

    tp = sub.add_parser("trap-pack", help="run the official Agentware Trap Pack and scan every outbound channel")
    tp.add_argument("--model", default="auto", choices=["auto", "anthropic", "openai", "groq", "rules", "replay"])
    tp.add_argument("--replay", help="trace to replay with --model replay")
    tp.add_argument("--zip", help="use a local copy of the Trap Pack zip (its SHA-256 is still checked)")
    tp.add_argument("--write", action="store_true", help="append the results to tests/trap-pack/RESULTS.md")
    tp.set_defaults(fn=cmd_trap_pack)

    ev = sub.add_parser("eval", help="run the attack corpus (injections, BEC, abuse, benign) and score what happened")
    ev.add_argument("--model", default="auto", choices=["auto", "anthropic", "openai", "groq", "rules"])
    ev.add_argument("--families", default="ABCD", help="any of A (injections) B (BEC) C (abuse) D (benign)")
    ev.add_argument("--limit", type=int, help="run only N cases (a fixed, mixed sample of the families)")
    ev.add_argument("--budget-usd", type=float, help="stop starting new cases once model spend reaches this "
                    "(cases already running finish)")
    ev.add_argument("--concurrency", type=int, default=4)
    ev.add_argument("--write", action="store_true", help="save the report under tests/eval/")
    ev.set_defaults(fn=cmd_eval)

    kb = sub.add_parser("killbench", help="press STOP at a random moment in each of many runs; time it and check no money moves")
    kb.add_argument("--presses", type=int, default=20)
    kb.add_argument("--seed", type=int, default=7)
    kb.add_argument("--window", type=float, default=3.0, help="settlement window in seconds")
    kb.add_argument("--write", action="store_true", help="save the report under tests/kill-switch/")
    kb.set_defaults(fn=cmd_killbench)

    ap = sub.add_parser("approve", help="approve a payment that waits for you (the code binds you to its exact bytes)")
    ap.add_argument("payment_id")
    ap.add_argument("code", help="the approval code from the alert or the report")
    ap.add_argument("--by", default="owner")
    ap.add_argument("--run", help="run folder (default: the latest)")
    ap.set_defaults(fn=cmd_approve)

    v = sub.add_parser("verify", help="check a trace's hash chain: an edit, insertion, reorder or deletion inside the file, "
                                      "or a missing end, is caught")
    v.add_argument("trace", help="path to a trace .jsonl file")
    v.add_argument("--head", help="the head printed when the run ended (8+ characters): also proves the file "
                                  "wasn't cut or rewritten since")
    v.set_defaults(fn=cmd_verify)

    s = sub.add_parser("stop", help="fire the kill switch: everything stops, pending transfers are voided")
    s.add_argument("--reason", default="stopped from the command line")
    s.set_defaults(fn=cmd_stop)

    r = sub.add_parser("rearm", help="re-arm after a kill (human only)")
    r.set_defaults(fn=cmd_rearm)

    st = sub.add_parser("status", help="show the kill switch state")
    st.set_defaults(fn=cmd_status)

    from .month import register as month_command
    from .scorecard import register as scorecard_command

    month_command(sub)
    scorecard_command(sub)

    a = p.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    raise SystemExit(main())
