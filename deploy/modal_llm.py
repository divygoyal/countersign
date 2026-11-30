"""gpt-oss-120b on one Modal GPU, served by vLLM behind an OpenAI-compatible API.

This is the optional second model for Countersign's model-swap comparison: the agent talks to it
through its existing OpenAI-compatible provider (`--model openai`, see `src/countersign/llm/openai_compat.py`).

    export MODAL_PROFILE=devanshug23                        # the workspace this was set up in
    modal run deploy/modal_llm.py::download                 # once: weights into a Volume, on CPU (no GPU billed)
    modal deploy deploy/modal_llm.py                        # start serving (the first request boots the GPU)
    modal app stop -y countersign-llm                       # stop: no container can start until the next deploy

Setup and checks are in deploy/README.md. The settings that bound spend:
- one GPU at most (`max_containers=1`), and no container is kept warm (`min_containers` stays 0);
- an idle container stops after `SCALEDOWN_S` seconds without requests;
- the weights load from a Volume, so the GPU is never billed while weights download.

A bigger run can deploy more for its own length (deploy/README.md, "100 months"), set at deploy time:

    COUNTERSIGN_LLM_GPU=H200 COUNTERSIGN_LLM_GPUS=4 COUNTERSIGN_LLM_WARM=4 COUNTERSIGN_LLM_INPUTS=128 \
        COUNTERSIGN_LLM_BATCH_TOKENS=8192 modal deploy deploy/modal_llm.py

Unset, each takes the value above (one H100, none warm, 32 requests at once, 2,048 batched tokens). The deploy
passes them to the container too (`env=` below), so vLLM's own limits always match Modal's routing.

Access needs the bearer key in the Modal secret `countersign-llm-key` (`VLLM_API_KEY`). vLLM's own key check only
covers paths under /v1, so a small ASGI guard (`GUARD_SOURCE`) puts the same check on every path except /health.
"""

import os

import modal

APP_NAME = "countersign-llm"
MODEL_ID = "openai/gpt-oss-120b"
MODEL_REVISION = "b5c939de8f754692c1647ca79fbf85e8c1e70f8a"  # pinned: the commit on Hugging Face as of 2026-11-30
SERVED_NAME = "openai/gpt-oss-120b"  # the id Groq uses for the same model, so traces of both runs compare directly
SECRET_NAME = "countersign-llm-key"  # holds VLLM_API_KEY
# H100, 80 GB: the MXFP4 weights (65 GB) fit with room for the KV cache (92k tokens). H200, 141 GB: the same
# Hopper kernels, with room for about ten times the KV cache, so one GPU serves 128 requests at once.
GPU = os.environ.get("COUNTERSIGN_LLM_GPU", "H100")
MAX_CONTAINERS = int(os.environ.get("COUNTERSIGN_LLM_GPUS", "1"))  # GPUs at most
WARM = int(os.environ.get("COUNTERSIGN_LLM_WARM", "0"))  # GPUs kept up from the deploy until `modal app stop`
MAX_INPUTS = int(os.environ.get("COUNTERSIGN_LLM_INPUTS", "32"))  # requests one container takes at once; more queue
# Modal adds a GPU once each container has this many requests (up to MAX_CONTAINERS); one GPU alone takes MAX_INPUTS
TARGET_INPUTS = max(1, MAX_INPUTS // 2) if MAX_CONTAINERS > 1 else MAX_INPUTS
BATCH_TOKENS = int(os.environ.get("COUNTERSIGN_LLM_BATCH_TOKENS", "2048"))  # vLLM --max-num-batched-tokens
SETTINGS = {"COUNTERSIGN_LLM_GPU": GPU, "COUNTERSIGN_LLM_GPUS": str(MAX_CONTAINERS), "COUNTERSIGN_LLM_WARM": str(WARM),
            "COUNTERSIGN_LLM_INPUTS": str(MAX_INPUTS), "COUNTERSIGN_LLM_BATCH_TOKENS": str(BATCH_TOKENS)}
SCALEDOWN_S = 3 * 60  # an idle container stops after this many seconds
PORT = 8000
MINUTES = 60
HF_DIR = "/root/.cache/huggingface"
WEIGHTS = f"{HF_DIR}/hub/models--{MODEL_ID.replace('/', '--')}/snapshots/{MODEL_REVISION}"

hf_cache = modal.Volume.from_name("countersign-hf-cache", create_if_missing=True)
vllm_cache = modal.Volume.from_name("countersign-vllm-cache", create_if_missing=True)  # torch.compile artefacts

download_image = (
    modal.Image.debian_slim(python_version="3.12")
    .uv_pip_install("huggingface_hub[hf_xet]==0.36.0")
    .env({"HF_HOME": HF_DIR, "HF_XET_HIGH_PERFORMANCE": "1"})
)

# The same base and vLLM version as Modal's gpt-oss example (modal-labs/modal-examples, gpt_oss_inference.py).
vllm_image = (
    modal.Image.from_registry("nvidia/cuda:12.8.1-devel-ubuntu22.04", add_python="3.12")
    .entrypoint([])
    .uv_pip_install("vllm==0.18.1", "huggingface_hub==0.36.0")
    .env({"HF_HOME": HF_DIR, "HF_HUB_OFFLINE": "1"})  # weights come from the Volume; never download on the GPU
)

# Written into the container at start and loaded by vLLM through --middleware.
GUARD_SOURCE = '''\
"""Every path except /health needs the bearer key (vLLM's own --api-key check covers only /v1/*)."""
import hashlib
import hmac
import os


class RequireKey:
    def __init__(self, app):
        self.app = app
        self.digest = hashlib.sha256(os.environ["VLLM_API_KEY"].encode()).digest()

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket") or scope.get("path") == "/health":
            return await self.app(scope, receive, send)
        auth = b""
        for name, value in scope.get("headers") or []:
            if name == b"authorization":
                auth = value
        scheme, _, token = auth.decode("latin-1").partition(" ")
        if scheme.lower() == "bearer" and hmac.compare_digest(
                hashlib.sha256(token.encode("latin-1")).digest(), self.digest):
            return await self.app(scope, receive, send)
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        await send({"type": "http.response.start", "status": 401,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": b'{"error": "Unauthorized"}'})
'''

app = modal.App(APP_NAME)


@app.function(image=download_image, volumes={HF_DIR: hf_cache}, cpu=8, memory=16384, timeout=60 * MINUTES)
def download() -> str:
    """Fetch the pinned weights into the Volume (CPU only). Skips the duplicate original/ and metal/ copies."""
    from huggingface_hub import snapshot_download

    path = snapshot_download(MODEL_ID, revision=MODEL_REVISION, ignore_patterns=["original/*", "metal/*"])
    hf_cache.commit()
    print(f"weights at {path}")
    return path


@app.function(
    image=vllm_image,
    gpu=GPU,
    volumes={HF_DIR: hf_cache, "/root/.cache/vllm": vllm_cache},
    secrets=[modal.Secret.from_name(SECRET_NAME)],
    env=SETTINGS,  # the same settings inside the container as at deploy time
    max_containers=MAX_CONTAINERS,
    min_containers=WARM or None,
    scaledown_window=SCALEDOWN_S,
    timeout=30 * MINUTES,
)
@modal.concurrent(max_inputs=MAX_INPUTS, target_inputs=TARGET_INPUTS)
@modal.web_server(port=PORT, startup_timeout=20 * MINUTES)
def serve():
    import os
    import pathlib
    import subprocess
    import threading

    guard_dir = pathlib.Path("/root/countersign_guard")
    guard_dir.mkdir(exist_ok=True)
    (guard_dir / "countersign_guard.py").write_text(GUARD_SOURCE)
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(p for p in (str(guard_dir), os.environ.get("PYTHONPATH")) if p))
    # On an H100, vLLM's default MXFP4 MoE path (Triton) ran out of GPU memory while repacking the expert weights
    # (2026-11-30, vLLM 0.18.1). The Marlin path repacks within the 80 GB.
    env["VLLM_MXFP4_USE_MARLIN"] = "1"

    cmd = [
        "vllm", "serve", WEIGHTS,
        "--served-model-name", SERVED_NAME,
        "--host", "0.0.0.0", "--port", str(PORT),
        "--middleware", "countersign_guard.RequireKey",  # the key itself reaches vLLM as VLLM_API_KEY, never argv
        "--tool-call-parser", "openai", "--enable-auto-tool-choice",  # the Clerk: tools with tool_choice="auto"
        "--reasoning-parser", "openai_gptoss",  # JSON mode applies to the final answer, not the hidden reasoning
        "--max-model-len", "32768",
        "--max-num-seqs", str(MAX_INPUTS),
        "--max-cudagraph-capture-size", str(MAX_INPUTS),
        "--max-num-batched-tokens", str(BATCH_TOKENS),
        "--gpu-memory-utilization", "0.93",
    ]
    print(*cmd, flush=True)
    proc = subprocess.Popen(cmd, env=env)

    def stop_if_vllm_dies():  # otherwise Modal would wait out startup_timeout on a GPU with nothing serving
        code = proc.wait()
        print(f"vLLM exited with code {code}; stopping this container", flush=True)
        os._exit(1)

    threading.Thread(target=stop_if_vllm_dies, daemon=True).start()
