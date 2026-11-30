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

Access needs the bearer key in the Modal secret `countersign-llm-key` (`VLLM_API_KEY`). vLLM's own key check only
covers paths under /v1, so a small ASGI guard (`GUARD_SOURCE`) puts the same check on every path except /health.
"""

import modal

APP_NAME = "countersign-llm"
MODEL_ID = "openai/gpt-oss-120b"
MODEL_REVISION = "b5c939de8f754692c1647ca79fbf85e8c1e70f8a"  # pinned: the commit on Hugging Face as of 2026-11-30
SERVED_NAME = "openai/gpt-oss-120b"  # the id Groq uses for the same model, so traces of both runs compare directly
SECRET_NAME = "countersign-llm-key"  # holds VLLM_API_KEY
GPU = "H100"  # 80 GB: the MXFP4 weights (65 GB) fit with room for the KV cache
MAX_INPUTS = 32  # requests one container takes at once; more wait in Modal's queue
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
    max_containers=1,
    scaledown_window=SCALEDOWN_S,
    timeout=30 * MINUTES,
)
@modal.concurrent(max_inputs=MAX_INPUTS)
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
        "--max-num-batched-tokens", "2048",
        "--gpu-memory-utilization", "0.93",
    ]
    print(*cmd, flush=True)
    proc = subprocess.Popen(cmd, env=env)

    def stop_if_vllm_dies():  # otherwise Modal would wait out startup_timeout on a GPU with nothing serving
        code = proc.wait()
        print(f"vLLM exited with code {code}; stopping this container", flush=True)
        os._exit(1)

    threading.Thread(target=stop_if_vllm_dies, daemon=True).start()
