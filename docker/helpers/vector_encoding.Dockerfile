# syntax=docker/dockerfile:1

FROM python:3.11-slim

ARG MODEL_ID=Alibaba-NLP/gte-gwen-0.6b

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HF_HOME=/opt/hf \
    TRANSFORMERS_CACHE=/opt/hf \
    HF_HUB_ENABLE_HF_TRANSFER=1 \
    TOKENIZERS_PARALLELISM=false \
    VECTOR_MODEL_ID=${MODEL_ID} \
    VECTOR_MODEL_DIR=/opt/vector-model \
    VECTOR_HOST=0.0.0.0 \
    VECTOR_PORT=8080

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir \
      --extra-index-url https://download.pytorch.org/whl/cpu \
      fastapi \
      "uvicorn[standard]" \
      numpy \
      safetensors \
      sentencepiece \
      tokenizers \
      transformers \
      torch

RUN mkdir -p /opt/vector-model /opt/hf

COPY docker/helpers/vector_encoding.server.py /app/server.py

RUN python - <<'PY'
from server import ensure_model_available

ensure_model_available()
PY

EXPOSE 8080

CMD ["python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8080"]
