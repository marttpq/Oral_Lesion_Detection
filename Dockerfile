# Unified Dockerfile for Google Cloud Run (Backend API + Auth + YOLO + DenseNet-BERT)
FROM python:3.10-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DEBIAN_FRONTEND=noninteractive \
    HF_HOME=/app/.cache/huggingface \
    PORT=8080

WORKDIR /app

# Install system dependencies required by OpenCV, PyTorch, and bcrypt
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libgl1 \
    libglib2.0-0 \
    libgomp1 \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Upgrade pip and install PyTorch CPU wheels first (keeps image smaller & faster)
RUN pip install --no-cache-dir --upgrade pip setuptools wheel && \
    pip install --no-cache-dir \
        torch==2.3.0+cpu \
        torchvision==0.18.0+cpu \
        --extra-index-url https://download.pytorch.org/whl/cpu

# Install backend + AI engine dependencies
COPY backend/requirements.txt ./backend_requirements.txt
COPY ai-engine/requirements.txt ./ai_requirements.txt
RUN pip install --no-cache-dir -r backend_requirements.txt && \
    pip install --no-cache-dir -r ai_requirements.txt

# Pre-download WangchanBERTa tokenizer & base weights into image cache
# so Cloud Run cold starts are fast and do not hit Hugging Face Hub at runtime
RUN python -c "from transformers import AutoTokenizer, AutoModel; \
    name = 'airesearch/wangchanberta-base-att-spm-uncased'; \
    AutoTokenizer.from_pretrained(name, use_fast=False); \
    AutoModel.from_pretrained(name)"

# Copy application code and model weights (.pt / .pth)
COPY main.py ./main.py
COPY backend ./backend
COPY ai-engine ./ai-engine

# Ensure static upload/output directories exist
RUN mkdir -p /app/static/uploads /app/static/outputs

EXPOSE 8080

# Cloud Run injects the PORT environment variable (default 8080)
CMD ["sh", "-c", "uvicorn main:app --host 0.0.0.0 --port ${PORT:-8080}"]
