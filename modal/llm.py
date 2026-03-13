"""Modal app serving Qwen2.5-72B-Instruct-AWQ via vLLM with OpenAI-compatible API."""

from __future__ import annotations

import modal

app = modal.App("pdf-converter-llm")

vllm_image = (
    modal.Image.debian_slim(python_version="3.11")
    .pip_install("vllm>=0.8.5")
)

model_volume = modal.Volume.from_name("vllm-model-cache", create_if_missing=True)

MODEL_NAME = "Qwen/Qwen2.5-VL-7B-Instruct"
SERVED_NAME = "Qwen/Qwen2.5-VL-7B-Instruct"
PORT = 8000


@app.function(
    image=vllm_image,
    gpu="A10G",
    volumes={"/models": model_volume},
    timeout=3600,
    max_containers=5,
    scaledown_window=60,
)
@modal.concurrent(max_inputs=64)
@modal.web_server(port=PORT, startup_timeout=1200)
def serve():
    import os
    import subprocess

    os.environ["HF_HOME"] = "/models/huggingface"
    os.environ["CUDA_MODULE_LOADING"] = "LAZY"

    subprocess.Popen(
        [
            "python3", "-m", "vllm.entrypoints.openai.api_server",
            "--model", MODEL_NAME,
            "--port", str(PORT),
            "--gpu-memory-utilization", "0.90",
            "--max-model-len", "16384",
            "--host", "0.0.0.0",
            "--enforce-eager",
            "--dtype", "half",
            "--served-model-name", SERVED_NAME,
        ]
    )
