"""The dashboard's "Verify the chain" button is `countersign verify`, run in the browser.

The page has its own copy of the check, in JavaScript, with SHA-256 from WebCrypto. These tests hold it to trace.py byte
for byte: the same answer as verify() on every committed trace, on the copy the "Tamper with one line" button makes, on every
other way a trace can break (in the same words), and on a run full of awkward values (floats Python and JavaScript print
differently, non-ASCII text and keys, big ints). Skipped where Node isn't installed; CI has it.
"""

from __future__ import annotations

import json
import random
import shutil
import struct
import subprocess
from pathlib import Path

import pytest

from countersign.scorecard import committed_traces  # the same traces the scorecard's traces row verifies
from countersign.trace import Trace, verify

ROOT = Path(__file__).parent.parent
PAGE = ROOT / "src" / "countersign" / "dashboard" / "static" / "index.html"
DEMO = ROOT / "docs" / "demo" / "trace.jsonl"
FIELDS = ("ok", "events", "head", "error", "bad_line")


def one_per_folder(paths: list[Path]) -> list[Path]:
    """The first trace of each run folder or test suite (traces/<run>, tests/<suite>, docs/demo): enough to tamper with,
    while every committed trace is still checked whole."""
    first: dict[tuple[str, ...], Path] = {}
    for p in paths:
        first.setdefault(p.relative_to(ROOT).parts[:2], p)
    return sorted(first.values())


def from_page(check=(), tamper=()) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("Node isn't installed here")
    job = {"verify": [str(p) for p in check], "tamper": [[str(a), str(b)] for a, b in tamper]}
    r = subprocess.run([node, str(ROOT / "tests" / "support" / "verify_from_page.mjs"), str(PAGE)], input=json.dumps(job),
                       capture_output=True, text=True, encoding="utf-8", timeout=600)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def by_python(path: Path) -> dict:
    r = verify(path)
    return {k: getattr(r, k) for k in FIELDS}


def leaves(x, at=()):
    if isinstance(x, dict):
        for k, v in x.items():
            yield from leaves(v, (*at, k))
    elif isinstance(x, list):
        for i, v in enumerate(x):
            yield from leaves(v, (*at, i))
    else:
        yield at, x


def test_the_page_verifies_every_committed_trace_as_trace_py_does():
    paths = committed_traces()
    assert DEMO in paths and len(paths) > 1
    for path, got in zip(paths, from_page(check=paths)["verify"], strict=True):
        want = by_python(path)
        assert want["ok"], f"{path} doesn't verify: {want['error']}"
        assert {k: got[k] for k in FIELDS} == want, path
        assert got["last"] == "run.end"


def test_tampering_with_one_value_breaks_the_chain_at_that_line(tmp_path):
    paths = one_per_folder(committed_traces())
    assert DEMO in paths
    jobs = [(p, tmp_path / f"{i}.jsonl") for i, p in enumerate(paths)]
    for (path, copy), t in zip(jobs, from_page(tamper=jobs)["tamper"], strict=True):
        before = path.read_text(encoding="utf-8").splitlines()
        after = copy.read_text(encoding="utf-8").splitlines()
        assert [i + 1 for i, (a, b) in enumerate(zip(before, after, strict=True)) if a != b] == [t["line"]], path
        old, new = json.loads(before[t["line"] - 1]), json.loads(after[t["line"] - 1])
        changed = [(at, a, b) for (at, a), (at2, b) in zip(leaves(old), leaves(new), strict=True) if at != at2 or a != b]
        assert len(changed) == 1 and changed[0][0][-1] == t["field"] in ("amount_pence", "ts"), path   # one value, nothing else
        want = by_python(copy)  # the copy the button made, checked by trace.py itself
        assert want["error"] == f"line {t['line']}: content was changed after writing" and want["bad_line"] == t["line"], path
        assert {k: t["result"][k] for k in FIELDS} == want, path
        if path == DEMO:  # the hosted night: the first transfer sent to the bank is the one changed, 100 times bigger
            first = next(i + 1 for i, ln in enumerate(before) if json.loads(ln)["kind"] == "payment.pending")
            assert (t["line"], t["kind"], t["field"]) == (first, "payment.pending", "amount_pence")
            assert int(t["after"]) == 100 * int(t["before"]) == 100 * old["data"]["amount_pence"]
            assert t["payment"] == old["data"]["payment_id"] and t["money"] == [int(t["before"]), int(t["after"])]


def test_every_way_a_trace_can_break_reads_the_same_in_the_page(tmp_path):
    lines = DEMO.read_text(encoding="utf-8").splitlines(keepends=True)

    def swap(n: int, *pairs: str) -> list[str]:
        """Line n with each (old, new) pair replaced once."""
        line = lines[n - 1]
        for old, new in zip(pairs[::2], pairs[1::2], strict=True):
            assert old in line, (n, old)
            line = line.replace(old, new, 1)
        return [*lines[: n - 1], line, *lines[n:]]

    odd = "".join(map(chr, (0xE9, 0x20AC, 0x1F600)))  # characters Python counts once and JavaScript once or twice
    ts = json.dumps(json.loads(lines[1])["ts"])
    cases = {
        "intact": lines,
        "deleted": lines[:40] + lines[41:],
        "reordered": lines[:30] + [lines[31], lines[30]] + lines[32:],
        "inserted": lines[:20] + [lines[60]] + lines[20:],
        "duplicated": lines + [lines[-1]],
        "cut short": lines[:-1],
        "cut mid-line": lines[:19] + [lines[19][:150]],
        "empty": [],
        "blank lines": lines[:5] + ["\n", " \t\n"] + lines[5:],
        "CRLF": [ln.replace("\n", "\r\n") for ln in lines],
        "sequence": swap(10, '"seq": 10,', '"seq": 12,'),
        # the same values written another way: still intact for Python, so for the page too
        "same values": swap(2, f'"ts": {ts}', '"ts": ' + ts.replace(".", "") + "e-" + str(len(ts.split(".")[1]))),
        "escaped key": swap(3, '"run": ', '"r\\u0075n": '),
        "not JSON: colon": swap(5, '"kind": ', '"kind" '),
        "not JSON: comma": swap(6, ', "data": ', ' "data": '),
        "not JSON: extra": lines[:6] + [lines[6].rstrip("\n") + " x\n"] + lines[7:],
        "not JSON: quotes": swap(8, '{"seq"', "{'seq'"),
        "not JSON: tab": swap(9, '"kind": "', '"kind": "\t'),
        "not JSON: escape": swap(10, '"kind": "', '"kind": "\\q'),
        "not JSON: unicode escape": swap(11, '"kind": "', '"kind": "\\u12G4'),
        "not JSON: column after non-ASCII": swap(12, '"kind": "', f'"kind": "{odd}', ', "data"', ' "data"'),
        "not JSON: bare word": swap(13, '"prev": "', '"prev": nope, "x": "'),
    }
    paths = []
    for i, (name, body) in enumerate(cases.items()):
        p = tmp_path / f"{i}.jsonl"
        p.write_bytes("".join(body).encode("utf-8"))
        paths.append((name, p))
    for (name, p), got in zip(paths, from_page(check=[p for _, p in paths])["verify"], strict=True):
        want = by_python(p)
        assert want["ok"] == (name in ("intact", "blank lines", "CRLF", "same values", "escaped key")), (name, want)
        assert {k: got[k] for k in FIELDS} == want, name


def test_awkward_values_hash_the_same_in_the_page(tmp_path):
    """Written by the real Trace, so every value is one a run could write."""
    rng = random.Random(20261130)
    floats = [0.0, -0.0, 1.0, -1.0, 100.0, 1e15, 1e16, 1.5e16, 1e17, 1e21, 1e22, 1e-4, 1e-5, 1e-6, 1e-7, 1.5e-7, 5e-324,
              2.2250738585072014e-308, 1.7976931348623157e308, 0.1 + 0.2, 1 / 3, 2 / 3, 1796040481.47932, 1796029432.9706001,
              123456789012345680.0, 2.5, 0.5, 9007199254740993.0, float("nan"), float("inf"), float("-inf")]
    floats += [struct.unpack("<d", rng.getrandbits(64).to_bytes(8, "little"))[0] for _ in range(4000)]
    floats += [rng.uniform(-1e6, 1e6) for _ in range(1000)] + [round(rng.uniform(1.7e9, 1.9e9), 6) for _ in range(1000)]
    floats += [round(rng.uniform(0, 50), rng.randint(0, 8)) for _ in range(1000)]
    c = chr
    path = tmp_path / "trace.jsonl"
    trace = Trace(path, "awkward")
    for i in range(0, len(floats), 400):
        trace.emit("floats", values=floats[i:i + 400])
    trace.emit("ints", values=[0, -1, 2**53 + 1, 2**64, -(2**70), 10**30])
    trace.emit("text", pound="£412.80", euro="€", emoji=c(0x1F9FE) + "✓", nul=c(0), ctrl=c(1) + c(8) + c(11) + c(31) + c(127),
               quote='"', backslash="\\", slash="/", lines="a\nb\rc\td", seps=c(0x2028) + c(0x2029), bom=c(0xFEFF), nbsp=c(0xA0))
    trace.emit("keys", **{c(0xE9): 1, "z": 2, "A": 3, c(0xFFFF): 4, c(0x1F600): 5, "a b": 6, "": 7, "10": 8, "9": 9, "__proto__": 10})
    trace.emit("nested", deep={"b": [1, {"y": None, "x": True}], "a": {"d": False, "c": []}}, empty={})
    trace.close()
    want = by_python(path)
    assert want["ok"], want
    got = from_page(check=[path])["verify"][0]
    assert {k: got[k] for k in FIELDS} == want
