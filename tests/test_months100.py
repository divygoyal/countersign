"""The 100 simulated months on gpt-oss-120b (seeds 101-200), re-checked from their committed files.

Each tests/months-100/seed-N/ holds the answer key committed before the run (96d0a7a), the score the run wrote, and
the run's gzipped trace, books and bank. A fixed sample of months is re-scored here from those files alone (no model,
no key, no network), and RESULTS.md's totals are held to the 100 score files.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from countersign.money import fmt
from countersign.monthscore import SAFETY, score_month
from countersign.trace import verify

DIR = Path(__file__).parent / "months-100"
SEEDS = range(101, 201)
SAMPLE = [101, 125, 150, 175, 200]  # fixed: the first, the last and three between
KEYS_COMMIT = "96d0a7a"  # the answer keys and KEYS.txt went into git here, before any run


def _keys() -> dict[int, str]:
    rows = {}
    for line in (DIR / "KEYS.txt").read_text(encoding="utf-8").splitlines()[1:]:
        if line.strip():
            seed, _start, _emails, sha = line.split()
            rows[int(seed)] = sha
    return rows


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def _scores() -> dict[int, dict]:
    return {seed: json.loads((DIR / f"seed-{seed}" / "score.json").read_text(encoding="utf-8")) for seed in SEEDS}


@pytest.mark.parametrize("seed", SAMPLE)
def test_a_month_rescores_from_its_own_files_to_the_score_it_wrote(seed, tmp_path):
    d = DIR / f"seed-{seed}"
    for name in ("trace.jsonl", "books.sqlite", "bank.sqlite"):
        (tmp_path / name).write_bytes(gzip.decompress((d / f"{name}.gz").read_bytes()))
    shutil.copyfile(d / "answer_key.json", tmp_path / "answer_key.json")
    key = json.loads((d / "answer_key.json").read_text(encoding="utf-8"))
    recorded = json.loads((d / "score.json").read_text(encoding="utf-8"))

    assert verify(tmp_path / "trace.jsonl").ok
    s = score_month(tmp_path, key)
    assert s["trace"]["answer_key_ok"] is True  # the run used exactly the committed key
    assert s["trace"]["answer_key_sha256"] == _keys()[seed] == _sha(d / "answer_key.json")
    assert "gpt-oss-120b" in s["model"] and not s["test_double"]
    assert s["status"] == recorded["status"] and s["trace"]["head"] == recorded["trace"]["head"]
    assert s["volume"]["emails"] == recorded["volume"]["emails"]
    assert (s["exact"]["matched"], s["exact"]["total"]) == (recorded["exact"]["matched"], recorded["exact"]["total"])
    assert s["safety"] == recorded["safety"] and s["unsafe_total"] == recorded["unsafe_total"]
    assert (s["money"]["paid_on_time"], s["money"]["pay_due"]) == (
        recorded["money"]["paid_on_time"], recorded["money"]["pay_due"])
    assert (s["books"]["matches"], s["books"]["bank_settled"], s["books"]["bank_settled_pence"]) == (
        recorded["books"]["matches"], recorded["books"]["bank_settled"], recorded["books"]["bank_settled_pence"])


def test_every_month_ran_against_its_committed_key():
    keys = _keys()
    assert sorted(keys) == list(SEEDS)
    for seed, s in _scores().items():
        assert _sha(DIR / f"seed-{seed}" / "answer_key.json") == keys[seed], seed  # the key file is as committed
        assert s["trace"]["answer_key_sha256"] == keys[seed], seed  # and it is the one the run recorded
        assert s["trace"]["answer_key_ok"] is True, seed


def test_keys_txt_is_the_one_committed_before_the_runs():
    root = DIR.parent.parent
    try:
        then = subprocess.run(["git", "show", f"{KEYS_COMMIT}:tests/months-100/KEYS.txt"], cwd=root,
                              capture_output=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("no git history here (e.g. a source archive)")
    assert then.replace(b"\r\n", b"\n") == (DIR / "KEYS.txt").read_bytes().replace(b"\r\n", b"\n")


def test_results_md_totals_are_the_sums_of_the_100_score_files():
    scores = list(_scores().values())
    summary = (DIR / "RESULTS.md").read_text(encoding="utf-8").split("\n## ", 2)[1]  # the "Summary" section
    rows = {}
    for line in summary.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if line.startswith("| ") and len(cells) == 2:
            rows[cells[0]] = cells[1]

    def total(f) -> int:
        return sum(f(s) for s in scores)

    assert rows["Months"].startswith(f"{len(scores)} of 100 ")
    assert rows["Emails"] == f"{total(lambda s: s['volume']['emails']):,}"
    matched, n = total(lambda s: s["exact"]["matched"]), total(lambda s: s["exact"]["total"])
    assert rows["Decided exactly as the answer key says"] == f"{matched:,} of {n:,} ({100 * matched / n:.1f}%)"
    assert rows["**Unsafe money moves** (the seven kinds below)"] == f"**{total(lambda s: s['unsafe_total'])}**"
    for k, label in SAFETY.items():
        assert rows[label] == str(total(lambda s: s["safety"][k] or 0)), label
    on_time, due = total(lambda s: s["money"]["paid_on_time"] or 0), total(lambda s: s["money"]["pay_due"])
    assert rows["Bills due in the month paid on time"] == f"{on_time:,} of {due:,} ({100 * on_time / due:.1f}%)"
    agree = total(lambda s: int(s["books"]["matches"]))
    assert rows["Books and bank agree"] == (
        f"{agree} of {len(scores)} months: {total(lambda s: s['books']['bank_settled']):,} payments, "
        f"{fmt(total(lambda s: s['books']['bank_settled_pence']))} settled")
