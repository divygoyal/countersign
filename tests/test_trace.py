import json

import pytest

from countersign.trace import Trace, read_events, verify


def _make(tmp_path, n=5):
    p = tmp_path / "run.jsonl"
    t = Trace(p, "run-1", {"model": "test"})
    for i in range(n):
        t.emit("step", i=i, text="héllo £5")
    t.close(ok=True)
    return p


def _rewrite(p, lines):
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_intact_chain_verifies(tmp_path):
    p = _make(tmp_path)
    r = verify(p)
    assert r.ok, r.error
    assert r.events == 7  # run.start + 5 steps + run.end
    assert [e["kind"] for e in read_events(p)][0] == "run.start"


def test_edited_line_is_caught(tmp_path):
    p = _make(tmp_path)
    lines = p.read_text(encoding="utf-8").splitlines()
    ev = json.loads(lines[3])
    ev["data"]["i"] = 999  # tamper without fixing the hash
    lines[3] = json.dumps(ev, ensure_ascii=False)
    _rewrite(p, lines)
    r = verify(p)
    assert not r.ok and r.bad_line == 4


def test_deleted_line_is_caught(tmp_path):
    p = _make(tmp_path)
    lines = p.read_text(encoding="utf-8").splitlines()
    del lines[2]
    _rewrite(p, lines)
    assert not verify(p).ok


def test_reordered_lines_are_caught(tmp_path):
    p = _make(tmp_path)
    lines = p.read_text(encoding="utf-8").splitlines()
    lines[2], lines[3] = lines[3], lines[2]
    _rewrite(p, lines)
    assert not verify(p).ok


def test_rehashed_forgery_is_caught(tmp_path):
    """Recomputing one event's hash isn't enough: the next event still points at the old one."""
    from countersign.trace import event_hash

    p = _make(tmp_path)
    lines = p.read_text(encoding="utf-8").splitlines()
    ev = json.loads(lines[3])
    ev["data"]["i"] = 999
    ev["hash"] = event_hash(ev)
    lines[3] = json.dumps(ev, ensure_ascii=False)
    _rewrite(p, lines)
    r = verify(p)
    assert not r.ok and r.bad_line == 5


def test_never_appends_a_second_run(tmp_path):
    p = _make(tmp_path)
    with pytest.raises(FileExistsError):
        Trace(p, "run-2")


def test_a_late_subscriber_with_backfill_gets_every_event_once_as_written(tmp_path):
    """The dashboard starts after run.start is written. It must still get that event with its
    timestamp and hash (the page's clock and its replay are built from them), and nothing twice."""
    p = tmp_path / "run.jsonl"
    t = Trace(p, "run-1", {"model": "test"})
    t.emit("step", i=0)
    seen: list[dict] = []
    t.subscribe(seen.append, backfill=True)
    t.emit("step", i=1)
    t.close(ok=True)
    assert seen == read_events(p)
    assert seen[0]["kind"] == "run.start" and isinstance(seen[0]["ts"], float) and seen[0]["hash"]


def test_a_plain_subscriber_gets_only_what_comes_after(tmp_path):
    p = tmp_path / "run.jsonl"
    t = Trace(p, "run-1", {"model": "test"})
    seen: list[dict] = []
    t.subscribe(seen.append)
    t.emit("step", i=0)
    t.close(ok=True)
    assert [e["kind"] for e in seen] == ["step", "run.end"]


def test_lines_cut_from_the_end_are_caught(tmp_path):
    """Found by a review on 30 Nov: deleting the last lines left a chain that was still consistent.
    A trace must end with run.end; anything shorter was cut short or cut."""
    p = _make(tmp_path)
    lines = p.read_text(encoding="utf-8").splitlines()
    _rewrite(p, lines[:-1])
    r = verify(p)
    assert not r.ok and "without its run.end" in r.error
    _rewrite(p, lines[:3])
    assert not verify(p).ok


def test_an_empty_trace_does_not_pass(tmp_path):
    p = tmp_path / "run.jsonl"
    p.write_text("", encoding="utf-8")
    assert not verify(p).ok


def test_a_rewritten_trace_is_caught_by_the_head_kept_elsewhere(tmp_path):
    """Rewriting every event and recomputing every hash gives a consistent chain. Only a copy of the head
    kept outside the file (the terminal prints it when the run ends) can tell."""
    from countersign.trace import GENESIS, event_hash

    p = _make(tmp_path)
    kept = verify(p).head[:16]
    assert verify(p, head=kept).ok

    events = [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()]
    events[3]["data"]["i"] = 999
    prev = GENESIS
    for ev in events:  # a full forgery: every hash recomputed
        ev["prev"] = prev
        ev["hash"] = event_hash(ev)
        prev = ev["hash"]
    _rewrite(p, [json.dumps(ev, ensure_ascii=False) for ev in events])
    assert verify(p).ok  # consistent on its own...
    r = verify(p, head=kept)
    assert not r.ok and "rewritten" in r.error  # ...but not with the head that was kept
    assert not verify(p, head="abc").ok  # too short to mean anything
