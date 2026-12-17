"""Token usage extraction for LLM responses.

Provides a single :class:`TokenUsage` value object and
:func:`extract_token_usage` helper used by the LLM telemetry wrapper so every
model call can report input, output, total, and cached token counts for cost
validation.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional


def _as_int(value: Any) -> Optional[int]:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _cached_from_details(details: Any) -> Optional[int]:
    """Extract a cached-token count from a provider usage details mapping."""
    if not isinstance(details, dict):
        return None
    for key in ("cache_read", "cached_tokens", "cache_read_input_tokens"):
        value = _as_int(details.get(key))
        if value is not None:
            return value
    return None


@dataclass(frozen=True)
class TokenUsage:
    """Normalized token usage for a single LLM request."""

    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cached_tokens: int = 0
    model: Optional[str] = None
    provider: Optional[str] = None

    @property
    def has_usage(self) -> bool:
        return bool(
            self.input_tokens
            or self.output_tokens
            or self.total_tokens
            or self.cached_tokens
        )

    def to_fields(self) -> Dict[str, Any]:
        """Return flattened telemetry fields for a log record."""
        fields: Dict[str, Any] = {}
        if self.has_usage:
            fields.update(
                {
                    "input_tokens": self.input_tokens,
                    "output_tokens": self.output_tokens,
                    "total_tokens": self.total_tokens,
                    "cached_tokens": self.cached_tokens,
                }
            )
        if self.model:
            fields["model"] = self.model
        if self.provider:
            fields["provider"] = self.provider
        return fields


def extract_token_usage(response: Any) -> TokenUsage:
    """Extract normalized token usage and model identity from an LLM response.

    Supports LangChain's ``usage_metadata`` shape and provider-style
    ``response_metadata`` payloads (OpenAI ``token_usage``, Anthropic style).
    Unknown or non-message responses yield an empty :class:`TokenUsage`.
    """
    if response is None or isinstance(response, (str, bytes)):
        return TokenUsage()

    input_tokens = 0
    output_tokens = 0
    total_tokens = 0
    cached_tokens = 0
    model: Optional[str] = None
    provider: Optional[str] = None

    meta = getattr(response, "usage_metadata", None)
    if isinstance(meta, dict):
        inp = _as_int(meta.get("input_tokens"))
        out = _as_int(meta.get("output_tokens"))
        tot = _as_int(meta.get("total_tokens"))
        if inp is not None:
            input_tokens = inp
        if out is not None:
            output_tokens = out
        if tot is not None:
            total_tokens = tot
        cached = _cached_from_details(
            meta.get("input_token_details") or meta.get("prompt_tokens_details")
        )
        if cached is not None:
            cached_tokens = cached

    resp_meta = getattr(response, "response_metadata", None)
    if isinstance(resp_meta, dict):
        token_usage = resp_meta.get("token_usage") or resp_meta.get("usage")
        if isinstance(token_usage, dict):
            mapping = {
                "prompt_tokens": "input",
                "completion_tokens": "output",
                "input_tokens": "input",
                "output_tokens": "output",
                "total_tokens": "total",
            }
            for source, target in mapping.items():
                value = _as_int(token_usage.get(source))
                if value is None:
                    continue
                if target == "input" and not input_tokens:
                    input_tokens = value
                elif target == "output" and not output_tokens:
                    output_tokens = value
                elif target == "total" and not total_tokens:
                    total_tokens = value
            cached = _cached_from_details(
                token_usage.get("prompt_tokens_details")
                or token_usage.get("input_token_details")
            )
            if cached is not None and not cached_tokens:
                cached_tokens = cached
        model = (
            resp_meta.get("model_name")
            or resp_meta.get("model")
            or resp_meta.get("model_id")
            or model
        )
        provider = (
            resp_meta.get("provider")
            or resp_meta.get("model_provider")
            or provider
        )

    if total_tokens == 0 and (input_tokens or output_tokens):
        total_tokens = input_tokens + output_tokens

    return TokenUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        cached_tokens=cached_tokens,
        model=str(model) if model else None,
        provider=str(provider) if provider else None,
    )
