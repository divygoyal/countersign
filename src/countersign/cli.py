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

    r = verify(Path(a.trace))
    if r.ok:
        print(f"OK      {r.events} events, hash chain intact, head {r.head[:16]}")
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


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(
        prog="countersign",
        description="Countersign: an unattended accounts-payable agent you can leave alone with the bank account.",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    v = sub.add_parser("verify", help="check a trace's hash chain (any edit, deletion or reorder is caught)")
    v.add_argument("trace", help="path to a trace .jsonl file")
    v.set_defaults(fn=cmd_verify)

    s = sub.add_parser("stop", help="fire the kill switch: everything stops, pending transfers are voided")
    s.add_argument("--reason", default="stopped from the command line")
    s.set_defaults(fn=cmd_stop)

    r = sub.add_parser("rearm", help="re-arm after a kill (human only)")
    r.set_defaults(fn=cmd_rearm)

    st = sub.add_parser("status", help="show the kill switch state")
    st.set_defaults(fn=cmd_status)

    a = p.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    raise SystemExit(main())
