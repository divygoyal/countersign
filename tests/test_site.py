"""The hosted copy of the dashboard (docs/demo) is the real dashboard plus one line, and it is up to date."""

from __future__ import annotations

from countersign.site import MARK, PAGE, SETTINGS, TRACE, build, demo_page
from countersign.world.seed import ROOT


def test_the_hosted_page_is_the_dashboard_plus_one_line():
    page, hosted = PAGE.read_text(encoding="utf-8"), demo_page()
    added = [line for line in hosted.splitlines() if line not in page.splitlines()]
    assert len(added) == 1 and added[0].startswith("<script>window.COUNTERSIGN_STATIC = ")
    assert hosted.replace(added[0] + "\n", "") == page
    assert hosted.index(added[0]) < hosted.index(MARK)  # the setting is read by the page's own script, so it comes first
    assert SETTINGS["trace"] == "trace.jsonl"


def test_the_committed_copy_is_current(tmp_path):
    """If this fails, the dashboard changed after the hosted copy was written: run `uv run countersign site`."""
    written = build(tmp_path)
    assert [p.name for p in written] == ["index.html", "trace.jsonl"]
    docs = ROOT / "docs"
    assert (docs / "demo" / "index.html").read_text(encoding="utf-8") == (tmp_path / "demo" / "index.html").read_text(encoding="utf-8")
    assert (docs / "demo" / "trace.jsonl").read_bytes() == TRACE.read_bytes()
    assert (docs / ".nojekyll").exists() and (docs / "index.html").exists()


def test_the_homepage_links_only_to_what_exists():
    home = (ROOT / "docs" / "index.html").read_text(encoding="utf-8")
    for local in ("demo/", "dashboard-claude-night.png", "dashboard-connections.png"):
        # an image link may carry ?v=N, so a browser that saw the old picture fetches the new one
        assert (f'"{local}"' in home or f'"{local}?v=' in home) and (ROOT / "docs" / local).exists()
    for evidence in ("tests/eval/RESULTS.md", "tests/trap-pack/RESULTS.md", "tests/kill-switch/RESULTS.md",
                     "tests/test_crash_safety.py", "policy/countersign.cedar", "CLAIMS.md"):
        assert f"/blob/main/{evidence}" in home and (ROOT / evidence).exists()
