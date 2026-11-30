"""`countersign site`: the hosted copy of the dashboard.

The dashboard is a local app: it talks to an agent on this machine. For people who want to
look before they clone, this writes a copy that needs no agent and no server. It is the same
page with one line added, which tells it to load a recorded night from a file and play it.
The copy goes in docs/demo/, which GitHub Pages serves next to the homepage (docs/index.html).

A test rebuilds it and compares, so the hosted copy can't drift from the real dashboard.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from .world.seed import ROOT

PAGE = Path(__file__).parent / "dashboard" / "static" / "index.html"
TRACE = ROOT / "traces" / "demo-night-claude-opus-5-5" / "trace.jsonl"
MARK = "<script>\n/* ============ icons (Lucide paths"  # where the page's own script starts
SETTINGS = {
    "trace": "trace.jsonl",
    "repo": "https://github.com/divygoyal/countersign",
    "note": "Claude Opus 5.5 handled nine supplier emails on its own while the owner was asleep, and three of them were attacks. "
            "STOP and approvals work when you run it yourself.",
}


def demo_page() -> str:
    page = PAGE.read_text(encoding="utf-8")
    if page.count(MARK) != 1:
        raise RuntimeError("the dashboard page changed shape: its script start wasn't found exactly once")
    return page.replace(MARK, f"<script>window.COUNTERSIGN_STATIC = {json.dumps(SETTINGS)};</script>\n{MARK}")


def build(out: Path) -> list[Path]:
    """Write <out>/demo/index.html and <out>/demo/trace.jsonl. Returns what was written."""
    demo = Path(out) / "demo"
    demo.mkdir(parents=True, exist_ok=True)
    (demo / "index.html").write_text(demo_page(), encoding="utf-8", newline="\n")
    shutil.copyfile(TRACE, demo / "trace.jsonl")
    (Path(out) / ".nojekyll").write_text("", encoding="utf-8")  # serve the files as they are
    return [demo / "index.html", demo / "trace.jsonl"]
