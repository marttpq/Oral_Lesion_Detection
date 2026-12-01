"""
Modal.com Serverless Deployment Wrapper for OralScan AI
Wraps the unified FastAPI app (main.py: Auth + YOLOv7 + YOLOv8 + DenseNet-BERT)
with 4 GB RAM, persistent Modal Volume for model weights, and scale-to-zero ($0 idle).

Setup & Deploy:
  1. modal setup
  2. modal volume create oralscan-weights
  3. modal volume put oralscan-weights ai-engine/yolo-service/yolov7.pt /yolov7.pt
     modal volume put oralscan-weights ai-engine/yolo-service/yolov8.pt /yolov8.pt
     modal volume put oralscan-weights ai-engine/densenet-bert-service/best_densenet121_img.pth /best_densenet121_img.pth
     modal volume put oralscan-weights ai-engine/densenet-bert-service/best_text.pth /best_text.pth
  4. modal deploy modal_app.py
"""

import os
import sys
from pathlib import Path
import modal

app = modal.App("oralscan-ai")

# Persistent Volume holding the 4 model weight files (~530 MB total)
weights_vol = modal.Volume.from_name("oralscan-weights", create_if_missing=True)

# Container image with PyTorch CPU + Backend + AI Engine dependencies + pre-cached WangchanBERTa
image = (
    modal.Image.debian_slim(python_version="3.11")
    .apt_install("build-essential", "libgl1", "libglib2.0-0", "libgomp1")
    .pip_install(
        "torch==2.3.0+cpu",
        "torchvision==0.18.0+cpu",
        extra_index_url="https://download.pytorch.org/whl/cpu",
    )
    .pip_install_from_requirements("backend/requirements.txt")
    .pip_install_from_requirements("ai-engine/requirements.txt")
    .env(
        {
            "HF_HOME": "/root/.cache/huggingface",
            "FUSION_ALPHA": "0.6",
            "PYTHONUNBUFFERED": "1",
        }
    )
    .run_commands(
        'python -c "from transformers import AutoTokenizer, AutoModel; '
        "name = 'airesearch/wangchanberta-base-att-spm-uncased'; "
        'AutoTokenizer.from_pretrained(name, use_fast=False); '
        'AutoModel.from_pretrained(name)"'
    )
    .add_local_file("main.py", remote_path="/app/main.py")
    .add_local_dir(
        "backend",
        remote_path="/app/backend",
        ignore=["__pycache__", "*.pyc", "static/uploads/*", "static/outputs/*"],
    )
    .add_local_dir(
        "ai-engine/yolo-service",
        remote_path="/app/ai-engine/yolo-service",
        ignore=["__pycache__", "*.pyc", "*.pt", "validation_debug"],
    )
    .add_local_dir(
        "ai-engine/densenet-bert-service",
        remote_path="/app/ai-engine/densenet-bert-service",
        ignore=["__pycache__", "*.pyc", "*.pth"],
    )
)


def _link_weights():
    """Symlink model weights from the mounted Modal Volume (/weights) into expected app paths."""
    weight_links = {
        "/weights/yolov7.pt": "/app/ai-engine/yolo-service/yolov7.pt",
        "/weights/yolov8.pt": "/app/ai-engine/yolo-service/yolov8.pt",
        "/weights/best_densenet121_img.pth": "/app/ai-engine/densenet-bert-service/best_densenet121_img.pth",
        "/weights/best_text.pth": "/app/ai-engine/densenet-bert-service/best_text.pth",
    }
    for src, dst in weight_links.items():
        src_path = Path(src)
        dst_path = Path(dst)
        if src_path.exists() and not dst_path.exists():
            dst_path.parent.mkdir(parents=True, exist_ok=True)
            dst_path.symlink_to(src_path)


@app.function(
    image=image,
    volumes={"/weights": weights_vol},
    secrets=[modal.Secret.from_name("oralscan-secrets")],
    memory=4096,         # 4 GB RAM for YOLOv7 + YOLOv8 + DenseNet-BERT
    cpu=2.0,             # 2 vCPUs
    timeout=300,         # 5 min max per request
    scaledown_window=300,  # Keep warm 5 mins after last request, then scale to 0 ($0 idle)
    max_containers=1,    # Keep /static/outputs served from same instance & control free credit usage
)
@modal.asgi_app()
def fastapi_app():
    os.chdir("/app")
    if "/app" not in sys.path:
        sys.path.insert(0, "/app")

    # Link weights from Modal Volume before importing main.py
    _link_weights()

    # Import and return your existing unified FastAPI app
    from main import app as oralscan_fastapi_app

    return oralscan_fastapi_app
