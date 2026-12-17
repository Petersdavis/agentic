"""Client for the local ``vector_encoding`` HTTP service.

The service is defined in [`docker-compose.yml`](docker-compose.yml:96) and
served by [`vector_encoding.server.py`](docker/helpers/vector_encoding.server.py:107).
It exposes ``POST /encode`` with ``{"text": "..."}`` and returns a normalized
embedding vector.

The client is best-effort: if the service is unreachable, :func:`encode_text`
returns ``None`` so callers can persist memories without embeddings rather
than failing ingestion.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any, Callable, Optional, Sequence
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = "8080"
DEFAULT_TIMEOUT_SECONDS = 60.0

#: Normalized model name matching ``storage.memory_store.DEFAULT_EMBEDDING_MODEL``.
DEFAULT_EMBEDDING_MODEL = "Qwen3-Embedding-0.6B"

#: Callable accepting text and returning an embedding, or ``None`` on failure.
EmbeddingCallable = Callable[[str], Optional[Sequence[float]]]


@dataclass
class EncodeResult:
    """Decoded response from the encoder service."""

    model_id: str
    dimension: int
    embedding: list[float]


def resolve_encode_url(
    base_url: Optional[str] = None,
    *,
    port: Optional[str] = None,
    host: Optional[str] = None,
) -> str:
    """Resolve the encoder ``/encode`` URL from arguments or env settings."""
    if base_url:
        return base_url.rstrip("/") + "/encode"
    env_url = os.getenv("VECTOR_ENCODING_URL")
    if env_url:
        return env_url.rstrip("/") + "/encode"
    resolved_host = host or DEFAULT_HOST
    resolved_port = (
        port
        or os.getenv("VECTOR_ENCODING_PORT")
        or DEFAULT_PORT
    )
    return f"http://{resolved_host}:{resolved_port}/encode"


def normalize_model_name(model_id: str) -> str:
    """Reduce a Hugging Face repo id to its bare model name."""
    return str(model_id or "").strip().rsplit("/", 1)[-1] or DEFAULT_EMBEDDING_MODEL


class EmbeddingClient:
    """Minimal synchronous client for the vector encoding service."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        *,
        port: Optional[str] = None,
        host: Optional[str] = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self._url = resolve_encode_url(base_url, port=port, host=host)
        self._timeout = timeout

    @property
    def url(self) -> str:
        return self._url

    def encode(self, text: str) -> Optional[EncodeResult]:
        """POST ``text`` and return the decoded embedding, or ``None``."""
        payload = json.dumps({"text": str(text)}).encode("utf-8")
        request = Request(
            self._url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=self._timeout) as response:
                body = json.loads(response.read().decode("utf-8"))
        except (HTTPError, URLError, TimeoutError, OSError, ValueError):
            return None
        embedding = body.get("embedding")
        if not isinstance(embedding, list) or not embedding:
            return None
        return EncodeResult(
            model_id=str(body.get("model_id") or DEFAULT_EMBEDDING_MODEL),
            dimension=int(body.get("dimension") or len(embedding)),
            embedding=[float(value) for value in embedding],
        )

    def encode_text(self, text: str) -> Optional[list[float]]:
        """Return only the embedding vector, or ``None`` on failure."""
        result = self.encode(text)
        return result.embedding if result is not None else None


def encode_text(
    text: str,
    *,
    base_url: Optional[str] = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> Optional[list[float]]:
    """Convenience helper: encode ``text`` using the default service URL."""
    return EmbeddingClient(base_url=base_url, timeout=timeout).encode_text(text)


def default_embedder() -> EmbeddingCallable:
    """Return a best-effort embedder bound to the default service URL."""
    client = EmbeddingClient()

    def _embed(text: str) -> Optional[Sequence[float]]:
        return client.encode_text(text)

    return _embed
