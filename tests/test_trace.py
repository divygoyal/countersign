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
