"""Print what the newest runs' traces say about the connectors.

A trace holds no chat id, no address, no token and no password, so this is safe to show in a log.
"""

from __future__ import annotations

import collections
import json
import pathlib
import sys

home = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".countersign")
traces = sorted(home.glob("runs/*/trace.jsonl"), key=lambda p: p.stat().st_mtime)[-3:]
if not traces:
    sys.exit(f"no runs under {home}")
SHOW = ("telegram.", "gmail.", "kill.", "phone.")
ALSO = {"message.received", "case.closed", "payment.approved", "payment.voided", "digest", "run.end"}
DETAIL = {"telegram.linked", "telegram.sent", "telegram.command", "telegram.ignored", "telegram.blocked",
          "gmail.connected", "gmail.error", "gmail.skipped", "gmail.taken", "kill.fired", "payment.approved"}
for t in traces:
    events = [json.loads(line) for line in t.read_text(encoding="utf-8").splitlines() if line.strip()]
    kinds = collections.Counter(e["kind"] for e in events)
    print(f"\n{t.parent.name}: {len(events)} events")
    print("  " + ", ".join(f"{k} x{n}" for k, n in sorted(kinds.items()) if k.startswith(SHOW) or k in ALSO))
    for e in events:
        if e["kind"] in DETAIL:
            print(f"    {e['kind']}: {json.dumps(e['data'], ensure_ascii=False)[:180]}")
    end = next((e["data"] for e in events if e["kind"] == "run.end"), {})
    print(f"  ended: {end.get('status', 'no run.end line')}")
