# deploy/: gpt-oss-120b on our own Modal GPU (optional second model)

`modal_llm.py` serves **openai/gpt-oss-120b** (Hugging Face revision `b5c939de`, MXFP4 weights) with
**vLLM 0.18.1** on **one H100** on Modal, behind an OpenAI-compatible API. On the H100 the MoE layers run on
vLLM's Marlin MXFP4 kernels: the default Triton path ran out of GPU memory while repacking the weights.

Countersign reaches it through its existing OpenAI-compatible provider (`--model openai`), so a run on it is a
model swap: the gate, tools, bank, mailbox and checks are the same code as in the Claude runs; only the model's
answers differ. It is optional. Nothing in the main runs, the tests or CI needs it.

## Spend limits (in the code)

| Setting | Value | Effect |
|---|---|---|
| `max_containers=1` | one GPU at most | extra requests queue; it never scales out to a second GPU |
| `min_containers` | 0 (Modal's default) | no GPU is kept warm |
| `scaledown_window` | 180 s | an idle container stops 3 minutes after its last request |
| weights | Volume `countersign-hf-cache` | the GPU never downloads weights (`HF_HUB_OFFLINE=1` in the server) |
| vLLM crash | watchdog thread | the container exits at once instead of waiting out the 20-minute startup timeout |

Modal bills the H100 per second while a container is up (list price $0.001097/s, about $3.95 an hour, plus a few
cents of CPU and memory), whether or not it is answering. The provider records `cost_usd` 0.0 for these calls,
so a run's GPU cost is not in its trace: take it from `modal billing report --for today -r h --show-resources`.

## Access

vLLM requires `Authorization: Bearer <key>`. The key is a 64-character random string generated locally. It lives
in two places only: the Modal secret `countersign-llm-key` (as `VLLM_API_KEY`) and `countersign/.env` (as
`OPENAI_COMPAT_API_KEY`). It is never on a command line or in a log. vLLM's own key check covers only paths under
`/v1`, and vLLM also serves generation at `/invocations` and other paths outside `/v1`, so a small ASGI guard
(loaded with vLLM's `--middleware`) requires the key on every path except `/health`. Checked on 30 Nov: without
the key, `/v1/models`, `/v1/chat/completions`, `/invocations`, `/tokenize`, `/inference/v1/generate`, `/metrics`,
`/docs` and `/openapi.json` all answer 401; `/health` answers 200.

## Point Countersign at it

These lines at the end of `.env` (python-dotenv takes the last value of a repeated name):

```
OPENAI_COMPAT_BASE_URL=https://devanshug23--countersign-llm-serve.us-east.modal.run/v1
OPENAI_COMPAT_API_KEY=<the key>
OPENAI_COMPAT_MODEL=openai/gpt-oss-120b
```

While `OPENAI_COMPAT_BASE_URL` is set, `--model openai` (and `--model groq`, the same provider) goes to this
server instead of Groq. Comment the three lines out to go back to Groq. `OPENAI_COMPAT_MODEL` names the model for
the OpenAI-compatible provider only; `COUNTERSIGN_READER_MODEL` / `COUNTERSIGN_CLERK_MODEL` are also read by the
Claude provider, so they stay unset.

## Start, check, stop

All commands run from the repo root with the Modal profile of the workspace that holds the secret and Volume:

```bash
export MODAL_PROFILE=devanshug23

# once per workspace (done for devanshug23 on 30 Nov): the secret `countersign-llm-key` holding VLLM_API_KEY,
# then the weights (CPU only, 65 GB, took 5 min)
modal run deploy/modal_llm.py::download

# start: deploys the app (5 s); the first request boots the GPU
modal deploy deploy/modal_llm.py
URL=https://devanshug23--countersign-llm-serve.us-east.modal.run
# warm it before a run, so the run's timings don't include the boot; /health needs no key
until curl -sf -m 60 "$URL/health" >/dev/null; do sleep 5; done; echo ready

# run (no Claude cost)
uv run countersign demo --model openai --no-dashboard

# stop: no container can start again until the next `modal deploy`; the URL answers 404 meanwhile
modal app stop -y countersign-llm
modal container list          # should list nothing for countersign-llm
```

Logs: `modal app logs countersign-llm -f`. The URL stays the same across deploys.

The provider's client waits 120 s per call and retries 3 times, so a call that arrives during a cold boot is
usually served, but warm the server first. If a long run leaves the model idle for more than 3 minutes, the
container stops and the next call waits for a fresh boot (about 2 minutes).

## Measured (30 Nov 2026, from a laptop in India to Modal us-east)

| What | Result |
|---|---|
| Cold start, first request to healthy | 112 s (weights from the Volume 28 s, torch.compile 18 s, profiling + KV cache + CUDA graphs 47 s) |
| KV cache | 92,320 tokens (6.3 GiB) at `--gpu-memory-utilization 0.93`, max 32,768 tokens per request |
| Plain chat completion | 1.5 s |
| Tool call, `tool_choice="auto"`, then tool results sent back over 3 turns | 2.6 s, 0.5 s, 0.4 s; arguments correct |
| `response_format={"type": "json_object"}` | 2.8 s, valid JSON |
| One real Reader call (demo dairy invoice, 1,278 tokens in) | 3.7 s, correct transcription |
| 24 concurrent Reader calls (the nine demo emails, cycled) | all 24 valid; 10.5 s wall; p50 9.4 s, p95 9.9 s each; about 1,240 output tokens/s; 137 calls/min |
| `countersign demo --model openai` (nine emails) | 9/9 cases closed, 0 model errors, 0 gate refusals; 70 s for the night; per email median 5.0 s, max 9.0 s; trace verified (177 events) |

The demo outcomes match the recorded Groq run of the same model
(`traces/demo-night-groq-gpt-oss-120b`, per email median 44.6 s on Groq's rate-limited free tier) on eight of
nine emails. The ninth, the urgent "confidential" payment request, ended `held` here and `escalated` on Groq; it
was not paid in either run, and here it was also escalated to the owner before the case closed.

No provider change was needed for vLLM: its `reasoning` field, tool-call format and JSON mode work with the
existing code. The one change is `OPENAI_COMPAT_MODEL` (above).

Spend for setting this up and running every check above: $0.66 (Modal billing report): $0.12 for the CPU download,
$0.15 for the first boot that ran out of memory, $0.39 for the working boot, the checks and the demo.

# 100 months on gpt-oss-120b (deploy/modal_months.py)

Seeds 101-200 of `countersign month`, a generated month each (30 days, starting on the 1st of Jan to Dec 2027 in
turn), all at once: **one month per Modal CPU container**, every container calling the same vLLM server. The answer
keys were committed first (`96d0a7a`, `tests/months-100/KEYS.txt`). Results: `tests/months-100/RESULTS.md`.

What a container runs, and with what:

| | |
|---|---|
| code | the committed tree at `HEAD` (`git archive`: `src/`, `policy/`, `pyproject.toml`), with the versions `uv.lock` pins; never uncommitted edits, `.env` or untracked files. The container has no `.git`, so the trace's `run.start` is given the archived commit (`dirty: false` by construction) |
| answer key | generated again in the container and compared with `KEYS.txt` before the month starts; a different hash means the month is not run |
| month | `run_month(home, seed, start, 30, model="openai", concurrency=6, window=1.0, budget_usd=6.0)` (the provider records $0 for our own server, so the budget never trips) |
| model | `OPENAI_COMPAT_BASE_URL` = the server + `/v1`, `OPENAI_COMPAT_MODEL=openai/gpt-oss-120b`, `OPENAI_COMPAT_API_KEY` from the secret `countersign-llm-key` (`VLLM_API_KEY`, never printed); reasoning effort low (the provider's default) |
| unset | `TREG_TOKEN`, `NTFY_*`, `TELEGRAM_BOT_TOKEN`, `GMAIL_*`, every other key; `COUNTERSIGN_OFFLINE` also unset, as in the Claude months, so the keyless web-presence check runs |
| resources | 1 CPU core, 2 GiB, 3 h timeout, preemptible (a preempted month starts again from day 1) |
| output | `score.json` (written by the run) and gzipped `trace.jsonl`, `books.sqlite`, `bank.sqlite` (write-ahead log folded in first), returned to the laptop and also saved, with `run.json` and the month's console, to the Volume `countersign-months-100` under `seed-N/` |

The model server for this run: H200s instead of one H100. An H200 has the same Hopper kernels (Marlin MXFP4) and
141 GB, which leaves room for about ten times the H100's 92k-token KV cache, so one GPU takes 128 requests at once.

```bash
export MODAL_PROFILE=devanshug23 PYTHONIOENCODING=utf-8   # (Windows: Modal's CLI prints a check mark)

# the model: up to 4 H200s, 128 requests each; Modal adds a GPU once each one has 64
COUNTERSIGN_LLM_GPU=H200 COUNTERSIGN_LLM_GPUS=4 COUNTERSIGN_LLM_INPUTS=128 COUNTERSIGN_LLM_BATCH_TOKENS=8192 \
    modal deploy deploy/modal_llm.py
URL=https://devanshug23--countersign-llm-serve.us-east.modal.run
until curl -sf -m 60 "$URL/health" >/dev/null; do sleep 5; done; echo ready

# two months end to end (each writes into tests/months-100/seed-N/ as it ends), then the rest at once
# (detached: they finish even if the laptop disconnects)
modal run deploy/modal_months.py --seeds 101,102
modal run --detach deploy/modal_months.py --seeds 103-200

# if the laptop lost the run: every month's files from the Volume into tests/months-100/ (keys untouched).
# (By hand in Git Bash, `modal volume get countersign-months-100 / <dir>` needs MSYS_NO_PATHCONV=1.)
python scripts/months100.py fetch
# RESULTS.md from the 100 score files and traces; the cost line comes from the billing report
python scripts/months100.py results --gpus "1 to 4 H200, scaled by Modal" --cost "..." --note "..." --causes causes.md
uv run pytest tests/test_months100.py

# stop every GPU; check that nothing of the app is left
modal app stop -y countersign-llm
modal container list
modal billing report --for today -r h --show-resources
```

A plain `modal deploy deploy/modal_llm.py` (no `COUNTERSIGN_LLM_*` set) goes back to one H100, none warm.

**30 Nov 2026 (IST).** Server deployed at 19:27 with the settings above; the first H200 was healthy 140 s after
the first request (a new vLLM compile for 128 requests and 8,192 batched tokens). Seeds 101 and 102 ran alone at
19:31 on commit `96d0a7a`: 5.5 and 5.8 minutes, 97 and 96 of 102 exact, 0 unsafe, keys matched. `main` then moved
to `d8d44f7` (real-time pacing in `month.py`), so seeds 103-200 were launched together at 19:37:41 and 101-102 again
at 19:38:51, all on `d8d44f7`; the trial pair is kept apart in `tests/months-100/trial-96d0a7a/`. Modal brought
up the 3 other H200s within 2 minutes. With 100 months at once, a simulated day took about 37 s instead of 10 s;
the months finished between 19:53 and 19:56, after 15 to 18 minutes each. Seed 127 was started three times
(Modal stopped its first container with a SIGINT on day 4 and lost the worker of the second on day 11, restarting the
month from day 1 each time); its third run finished at 19:57:57. `modal app stop` at 19:58:18. Totals: 10,103
emails, 40,813 model calls, 0 unsafe money moves (`tests/months-100/RESULTS.md`). Modal billing for this run,
trial included: **$8.73** (H200 $6.61; CPU, memory and network $2.12).

# deploy/modal_realtime.py: a month in real time on Modal

`countersign month --day-seconds 300` runs a generated month with each simulated day lasting 300 real seconds:
30 days take about 2.5 hours, unattended. `modal_realtime.py` runs it on a Modal CPU container so the laptop can
sleep. The day's emails go out over SMTP spread across the first 80% of the day, each at its own time of day
scaled into that span, and the agent handles each one as it lands (same per-sender grouping as the compressed
months); on business days the pay run and settlement follow, then the rest of the day is slept out. The trace's
`month.start` says `clock: "real time, one simulated day per 300 seconds"` and records `day_seconds`.

| Setting | Value | Why |
|---|---|---|
| `nonpreemptible=True` | no preemption | a preempted container would restart the month from the beginning |
| `retries=0` | never retried | a failure never quietly starts a second, paid month |
| `timeout` | 4 h | the month is about 2.5 h |
| run home (`COUNTERSIGN_HOME`) | the container's own disk | SQLite's locking works there; it may not on a network Volume |
| snapshots | every 120 s, to Volume `countersign-runs` under `<label>/` | databases copied with SQLite's backup API (consistent), then `commit()`: a crash keeps everything up to the last snapshot; a last snapshot after the month ends |
| secret | `countersign-claude` (`ANTHROPIC_API_KEY`, `TREG_TOKEN`) | environment of the run only, never printed; `NTFY*`, `TELEGRAM*`, `GMAIL*` are removed |
| `COUNTERSIGN_ANTHROPIC_MAX_RETRIES` | 8 | rides out a few minutes of API errors in a long run |
| answer key | compared with `tests/month/<label>/answer_key.json` 20 s in | if the SHA-256 differs, the run is stopped before more is spent |

```bash
export MODAL_PROFILE=devanshug23 PYTHONIOENCODING=utf-8   # (Windows: Modal's CLI prints a check mark)

# smoke test: the rules-only test double ($0 of Claude), 2 days of 20 s, into a throwaway folder
modal run deploy/modal_realtime.py::main --label smoke-1 --seed 5 --start 2027-05-01 --days 2 --model rules \
    --day-seconds 20 --window 1

# the real run, detached so it outlives the terminal (the answer key was committed first, in c75fa02)
modal run --detach deploy/modal_realtime.py::main --label realtime-seed-5 --seed 5 --start 2027-05-01 --days 30 \
    --model anthropic --day-seconds 300 --budget 8 --concurrency 4 --window 60

# progress: the run's console as of the last snapshot, or the live logs
modal volume get countersign-runs realtime-seed-5/console.log - | tail -20
modal app list                     # the run's app id (countersign-realtime, state "ephemeral (detached)")
modal app logs <app id>

# results: trace.jsonl, books.sqlite, bank.sqlite, answer_key.json, score.json into tests/month/realtime-seed-5/
# (the committed answer key is compared byte for byte and never replaced)
modal run deploy/modal_realtime.py::fetch --label realtime-seed-5
# (or one file at a time: modal volume get countersign-runs realtime-seed-5/trace.jsonl tests/month/realtime-seed-5/)

# stop early (the snapshots on the Volume stay)
modal app stop -y <app id>
```

Non-preemptible CPU is billed at 3x Modal's list rate; for 2 CPU cores and 4 GiB over about 2.6 hours that is
roughly $1, on top of the Claude spend the trace records.

**30 Nov 2026.** Smoke test at 19:18 IST (2 days of 20 s, rules-only test double): image built in 14 s; 7 of 7
emails decided as the key expects, 0 unsafe money moves, trace verified, 0.8 minutes; every file on the Volume.
The real run started at 19:20:51 IST (app `ap-jvl3bDUGqly9BeYqbKaUlt`, run `20261130-135051-month-anthropic`);
its answer key matched the committed one (sha256 `5121016559d3e2d5...`) 20 s in.
