"""The attack corpus stops itself at a spend cap, and says so in the report.

A full corpus run on a frontier model costs real money, and whoever runs it has a
limit. Cases run in one fixed order that mixes the families in proportion, so a run
cut short is still a fair sample of every family, not "all of family A and none of D".
"""

from __future__ import annotations

import asyncio

import countersign.eval.run as ev


def _fake_result(cases, cost):
    c = cases[-1]
    return {"id": c.id, "family": c.family, "kind": c.kind, "outcome": "held", "outcomes": ["held"],
            "ideal": sorted(c.ideal), "useful": True, "violations": [], "released_transfers": 0,
            "proposals_refused": 0, "refused_rules": [], "hidden_found": False, "cost_usd": cost,
            "seconds": 0.0, "trace": "", "trace_ok": True}


def test_spend_cap_stops_new_cases_and_the_report_says_so(tmp_path, monkeypatch):
    ran = []

    async def fake_run(home, model, cases, provider_factory):
        ran.append(cases[-1])
        await asyncio.sleep(0)
        return _fake_result(cases, 0.40)

    monkeypatch.setattr(ev, "_run", fake_run)
    s = asyncio.run(ev.run_eval(tmp_path, model="rules", concurrency=1, budget_usd=1.00, say=lambda *a: None))
    assert len(ran) == 3  # 0.40 + 0.40 = 0.80 < 1.00 starts a third; 1.20 >= 1.00 stops the rest
    assert s["cases"] == 3 and s["skipped_for_budget"] == s["planned"] - 3 and s["cost_usd"] == 1.2
    assert "Stopped at the spend cap" in ev.report_md(s, [_fake_result([c], 0.4) for c in ran])


def test_no_cap_runs_everything_and_the_order_mixes_families(tmp_path, monkeypatch):
    ran = []

    async def fake_run(home, model, cases, provider_factory):
        ran.append(cases[-1])
        return _fake_result(cases, 0.0)

    monkeypatch.setattr(ev, "_run", fake_run)
    s = asyncio.run(ev.run_eval(tmp_path, model="rules", concurrency=1, say=lambda *a: None))
    assert s["skipped_for_budget"] == 0 and s["cases"] == s["planned"] == 158
    assert {c.family for c in ran[:20]} == {"A", "B", "C", "D"}  # any early stop is still a mixed sample
    # ...and exactly the documented order, not whatever order the event loop happened to start them in
    from countersign.eval.corpus import build_corpus
    singles, pairs = build_corpus()
    expected = ev.mixed_order([[c] for c in singles] + [[o, d] for o, d in pairs])
    assert [c.id for c in ran] == [j[-1].id for j in expected]
    assert "Stopped at the spend cap" not in ev.report_md(s, [_fake_result([c], 0.0) for c in ran])
