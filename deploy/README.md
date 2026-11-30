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
