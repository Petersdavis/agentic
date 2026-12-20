import os
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import torch
import torch.nn.functional as F
from fastapi import FastAPI, HTTPException
from huggingface_hub import snapshot_download
from pydantic import BaseModel, Field
from transformers import AutoModel, AutoTokenizer


MODEL_ID = os.getenv("VECTOR_MODEL_ID", "Qwen/Qwen3-Embedding-0.6B")
MODEL_DIR = Path(os.getenv("VECTOR_MODEL_DIR", "/opt/vector-model"))
MAX_LENGTH = int(os.getenv("VECTOR_MAX_LENGTH", "2048"))
DEVICE = "cuda" if torch.cuda.is_available() else "cpu"
TORCH_DTYPE = torch.float16 if DEVICE == "cuda" else torch.float32


@dataclass(slots=True)
class EncoderState:
    tokenizer: Any
    model: Any


state: EncoderState | None = None


class EncodeRequest(BaseModel):
    text: str = Field(..., min_length=1, description="Text chunk to encode")


class EncodeResponse(BaseModel):
    model_id: str
    model_dir: str
    dimension: int
    embedding: list[float]


def last_token_pool(last_hidden_state: torch.Tensor, attention_mask: torch.Tensor) -> torch.Tensor:
    """Pool the last non-padding token, as Qwen3-Embedding is trained to do."""
    left_padding = attention_mask[:, -1].sum() == attention_mask.shape[0]
    if left_padding:
        return last_hidden_state[:, -1]
    sequence_lengths = attention_mask.sum(dim=1) - 1
    batch_size = last_hidden_state.shape[0]
    return last_hidden_state[
        torch.arange(batch_size, device=last_hidden_state.device), sequence_lengths
    ]


def ensure_model_available() -> Path:
    """Ensure model files exist; the directory is expected to be pre-populated.

    The model is downloaded on the host (or into a mounted volume) rather than
    at container build time. See the repository README for the download command.
    """
    if (MODEL_DIR / "config.json").exists():
        return MODEL_DIR
    if os.getenv("VECTOR_ALLOW_DOWNLOAD", "").strip().lower() not in {"1", "true", "yes"}:
        raise RuntimeError(
            f"Embedding model files not found in {MODEL_DIR}. "
            "Download the model on the host and mount it into the container "
            "(see README: Download the embedding model), or set "
            "VECTOR_ALLOW_DOWNLOAD=1 to allow an in-container download."
        )
    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    snapshot_download(
        repo_id=MODEL_ID,
        local_dir=str(MODEL_DIR),
        local_dir_use_symlinks=False,
    )
    return MODEL_DIR


def load_state() -> EncoderState:
    model_dir = ensure_model_available()
    tokenizer = AutoTokenizer.from_pretrained(
        model_dir,
        local_files_only=True,
        trust_remote_code=True,
    )
    model = AutoModel.from_pretrained(
        model_dir,
        local_files_only=True,
        trust_remote_code=True,
        torch_dtype=TORCH_DTYPE,
    )
    model.eval()
    model.to(DEVICE)
    return EncoderState(tokenizer=tokenizer, model=model)


def encode_text(text: str) -> list[float]:
    if state is None:
        raise RuntimeError("Model state is not loaded")

    inputs = state.tokenizer(
        text,
        return_tensors="pt",
        truncation=True,
        max_length=MAX_LENGTH,
        padding=False,
    )
    inputs = {key: value.to(DEVICE) for key, value in inputs.items()}

    with torch.inference_mode():
        outputs = state.model(**inputs)
        pooled = last_token_pool(outputs.last_hidden_state, inputs["attention_mask"])
        normalized = F.normalize(pooled, p=2, dim=1)

    embedding = normalized[0].detach().cpu().to(torch.float32).tolist()
    return [float(value) for value in embedding]


@asynccontextmanager
async def lifespan(_: FastAPI):
    global state
    state = load_state()
    yield


app = FastAPI(title="Vector Encoding Service", version="1.0.0", lifespan=lifespan)


@app.get("/health")
def health() -> dict[str, str]:
    return {
        "status": "ready" if state is not None else "starting",
        "model_id": MODEL_ID,
        "model_dir": str(MODEL_DIR),
        "device": DEVICE,
    }


@app.post("/encode", response_model=EncodeResponse)
def encode(request: EncodeRequest) -> EncodeResponse:
    try:
        embedding = encode_text(request.text)
    except Exception as exc:  # pragma: no cover - surfaced to container logs
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    return EncodeResponse(
        model_id=MODEL_ID,
        model_dir=str(MODEL_DIR),
        dimension=len(embedding),
        embedding=embedding,
    )
