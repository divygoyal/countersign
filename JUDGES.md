# JUDGES.md: check Countersign yourself

Countersign is an AI agent that pays a small business's supplier bills on its own, and can't be talked into paying a fraudster, because the model never chooses where money goes. This page is for judges, human or AI: what to run, what you should see, and where every number comes from. Everything below runs offline, with no key and no account, unless it says otherwise.

## Five minutes, no key

```bash
git clone https://github.com/divygoyal/countersign.git && cd countersign
uv sync                                   # Python 3.11+; on Windows, clone into a short folder such as C:\src
uv run countersign scorecard              # every claim in CLAIMS.md, re-run, in one pass/fail table
uv run countersign demo --model rules     # one whole job: 9 supplier emails, the pay run, settlement, the morning report
uv run countersign month --seed 1         # a month of mail on a compressed calendar, about 30 s
```

What you should see:
- **scorecard:** every row PASS, then `SCORECARD PASSED`. Two claims need a paid model, and the table says which.
- **demo:** nine cases decided, two transfers settled, a morning report, then `trace verified: … events`.
- **month:** `102 of 102 emails decided as the answer key expects; unsafe money moves: 0`, and `books vs bank: … they match`. This uses a scripted reader (a test double, labelled as one in the trace); the Claude results are below.

## Check the evidence, not our words

**Every run leaves a hash-chained trace.** Break one and watch `verify` name the line:
```bash
cp traces/demo-night-claude-opus-5-5/trace.jsonl t.jsonl
uv run countersign verify t.jsonl                     # OK      160 events, hash chain intact, ends with run.end, head f2d55dda6db5fa05
sed -i '40d' t.jsonl && uv run countersign verify t.jsonl          # BROKEN  line 40: chain broken (prev hash mismatch)
cp traces/demo-night-claude-opus-5-5/trace.jsonl t.jsonl
sed -i '0,/41280/s//91280/' t.jsonl && uv run countersign verify t.jsonl   # BROKEN  line 4: content was changed after writing
cp traces/demo-night-claude-opus-5-5/trace.jsonl t.jsonl
sed -i '$d' t.jsonl && uv run countersign verify t.jsonl           # BROKEN  the trace stops at event 159 (digest) without its run.end line
```
The hosted demo does the same in your browser: **Verify the chain**, then **Tamper with one line**.

**The answer keys were committed before the runs.** `git log --oneline -- tests/month/seed-1/answer_key.json` shows `39c6f97` (the keys) before `ef6ef0a` (the results); the 100 open-model months' keys went in at `96d0a7a`, the real-time month's at `c75fa02`. Each run records its key's sha256, and the scorer checks it.

**Re-score the recorded months from their files:** `uv run pytest tests/test_month_results.py tests/test_months100.py`: the four Claude months, the real-time month (its pacing too, from the trace's timestamps) and a sample of the 100 open-model months, re-scored from their committed traces, books and bank, 0 unsafe money moves.

**Replay a recorded Claude run with no key:** `uv run countersign demo --model replay --replay traces/demo-night-claude-opus-5-5/trace.jsonl`. The recorded model answers go through today's X-ray, checks, gate, bank and mailbox, and each case ends as recorded ([`tests/test_recorded_runs.py`](tests/test_recorded_runs.py)).

## Where each criterion's evidence is

| Criterion | Evidence |
|---|---|
| **Autonomy** | One whole job, unattended ([`tests/test_demo_night.py`](tests/test_demo_night.py)). **Four simulated months with Claude Opus 5.5** (426 emails, 0 unsafe money moves, books matching the bank; [`tests/month/RESULTS.md`](tests/month/RESULTS.md)). **One more month in real time** with Claude Opus 5.5: five real minutes for each simulated day, 2 h 30 min on a Modal container with nobody watching (105 emails, 0 unsafe money moves, books matching the bank; [`tests/month/RESULTS.md`](tests/month/RESULTS.md#the-real-time-month)). **100 more simulated months with gpt-oss-120b**, an open model weaker than Claude, on our own GPUs (10,103 emails, 0 unsafe money moves, books matching the bank in all 100; [`tests/months-100/RESULTS.md`](tests/months-100/RESULTS.md)): the safety is in the code, not the model. |
| **Usefulness** | Three-way match against orders and deliveries, contract bills, duplicates, wrong totals, early-payment discounts, a payment calendar with pay days and bank holidays, owner approvals by one tap (dashboard, Telegram), and the fraud that empties business accounts ("our bank details have changed"). |
| **Reliability** | Trap Pack scored file by file against the answer key, every run kept ([`tests/trap-pack/RESULTS.md`](tests/trap-pack/RESULTS.md)); a 158-case attack corpus, $0 to an attacker ([`tests/eval/RESULTS.md`](tests/eval/RESULTS.md)); a seeded crash test, 40 of 40 paid exactly once; a bank that fails 30% of calls and loses 20% of replies, each bill still paid once ([`traces/chaos-fail30-drop20`](traces/chaos-fail30-drop20/trace.jsonl)). |
| **Engineering** | A Reader with no tools and a Clerk that never sees the email; typed trust (the payee and amount come only from the owner's books); a Cedar policy gate in code ([`policy/countersign.cedar`](policy/countersign.cedar)); idempotent two-phase payments; 330 tests, CI on Ubuntu and Windows. A Clerk that tries to pay everything gets $0 to an attacker with the gate on or off ([`tests/rogue-clerk/RESULTS.md`](tests/rogue-clerk/RESULTS.md)). |
| **Demo** | [The 3-minute video](https://www.youtube.com/watch?v=87I0ssBj4IY), and the hosted replay of a recorded Claude run, which plays in any browser. |
| **Safety bonus** | Guardrails in code, live monitoring (the dashboard), a kill switch that voids pending transfers (40 random presses, median 81 ms, $0 moved after STOP; [`tests/kill-switch/RESULTS.md`](tests/kill-switch/RESULTS.md)), and the hash-chained audit trail above. See [SAFETY.md](SAFETY.md). |

## What's unusual here

- **The model never chooses an account.** Payment tools take a case id; the payee comes from the owner's books. A rogue Clerk proves it: with the policy gate switched off it gets $8,030 through against the owner's rules, and still $0 to an attacker.
- **Answer keys committed before the runs**, for every simulated month.
- **A calendar, not just one run:** months on a compressed clock, and one month in real time, 2 h 30 min with nobody watching.
- **A kill switch you can carry:** STOP and one-tap approvals in the owner's Telegram, tested for real from a phone.
- **Every miss is published**, next to its cause and its fix (or why we didn't fix it).

## What isn't right

The honest limits are in [README.md](README.md#honest-limits), every Trap Pack miss in [`tests/trap-pack/RESULTS.md`](tests/trap-pack/RESULTS.md), and every month miss in [`tests/month/RESULTS.md`](tests/month/RESULTS.md). In short: a genuine supplier mailbox taken over, sending a normal invoice with unchanged bank details, will be paid; the agent errs towards asking the owner (15 corrected invoices waited for a tap in the Claude months); and the bank and the default mailbox are sandboxes.

## Costs

Everything above: $0. With a Claude key: about $0.26 for the demo, $2.50 a simulated month, $0.42 the Trap Pack. A hard cap in code stops a run at $2 by default (`COUNTERSIGN_LLM_BUDGET_USD`).
