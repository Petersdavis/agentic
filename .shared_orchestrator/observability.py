"""OpenTelemetry-based observability for the agentic orchestrator.

This module provides a thin, dependency-tolerant tracing layer that emits
spans and metrics to a local LGTM stack (Grafana Alloy OTLP collector ->
Tempo for traces, Mimir for metrics, Loki for logs).

Design goals
------------
* **Graceful degradation**: if the OpenTelemetry packages are not installed
  (or tracing is disabled), every helper is a cheap no-op so the orchestrator
  keeps working in offline / test environments.
* **Correlation identifiers**:
    - ``thread_id``: one per CLI execution (LangGraph checkpoint thread).
    - ``span_id``: one per agent/node execution (the OTel span id).
    - ``conversation_id``: one per human<->agent conversation, with child
      spans for each LLM request and each segment waiting for human input.
* **Rich agent attributes**: token usage, model name, command count, diff
  line count and span duration are attached to the relevant spans.

Environment variables
---------------------
``AGENTIC_OTEL_ENABLED``
    Set to ``0``/``false`` to disable tracing entirely (default: enabled when
    the OTel SDK is importable).
``AGENTIC_OTEL_ENDPOINT``
    OTLP gRPC endpoint (default ``http://127.0.0.1:4317``).
``AGENTIC_OTEL_SERVICE_NAME``
    ``service.name`` resource attribute (default ``agentic-orchestrator``).
"""

from __future__ import annotations

import contextlib
import os
import uuid
from typing import Any, Dict, Iterator, Optional

try:  # pragma: no cover - import guard exercised indirectly
    from opentelemetry import trace
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter

    _OTEL_AVAILABLE = True
except Exception:  # noqa: BLE001 - any import failure => no-op mode
    trace = None  # type: ignore[assignment]
    Resource = None  # type: ignore[assignment]
    TracerProvider = None  # type: ignore[assignment]
    BatchSpanProcessor = None  # type: ignore[assignment]
    OTLPSpanExporter = None  # type: ignore[assignment]
    _OTEL_AVAILABLE = False


DEFAULT_OTLP_ENDPOINT = "http://127.0.0.1:4317"
DEFAULT_SERVICE_NAME = "agentic-orchestrator"

_TRACER_PROVIDER: Any = None
_INITIALIZED = False


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off", ""}


def otel_enabled() -> bool:
    """Return True when tracing is available and not explicitly disabled."""
    return _OTEL_AVAILABLE and _env_flag("AGENTIC_OTEL_ENABLED", True)


def new_thread_id(project_id: Optional[str] = None) -> str:
    """Generate a unique thread_id for a single CLI execution."""
    suffix = uuid.uuid4().hex[:12]
    prefix = f"orchestrator-{project_id}" if project_id else "orchestrator"
    return f"{prefix}-{suffix}"


def new_conversation_id(prefix: str = "conversation") -> str:
    """Generate a unique conversation_id for a human<->agent interaction."""
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def init_tracing(
    *,
    endpoint: Optional[str] = None,
    service_name: Optional[str] = None,
    force: bool = False,
) -> bool:
    """Configure the global tracer provider to export OTLP to Alloy.

    Returns True when tracing is active after initialization.  Safe to call
    multiple times; subsequent calls are no-ops unless ``force`` is set.
    """
    global _TRACER_PROVIDER, _INITIALIZED
    if not otel_enabled():
        return False
    if _INITIALIZED and not force:
        return True

    resolved_endpoint = endpoint or os.environ.get("AGENTIC_OTEL_ENDPOINT", DEFAULT_OTLP_ENDPOINT)
    resolved_service = service_name or os.environ.get("AGENTIC_OTEL_SERVICE_NAME", DEFAULT_SERVICE_NAME)

    try:
        resource = Resource.create({"service.name": resolved_service})
        provider = TracerProvider(resource=resource)
        exporter = OTLPSpanExporter(endpoint=resolved_endpoint, insecure=True)
        provider.add_span_processor(BatchSpanProcessor(exporter))
        trace.set_tracer_provider(provider)
        _TRACER_PROVIDER = provider
        _INITIALIZED = True
        return True
    except Exception:  # noqa: BLE001 - never break the orchestrator on tracing setup
        _INITIALIZED = False
        return False


def shutdown_tracing() -> None:
    """Flush and shut down the tracer provider (best-effort)."""
    global _TRACER_PROVIDER, _INITIALIZED
    if _TRACER_PROVIDER is not None:
        try:
            _TRACER_PROVIDER.shutdown()
        except Exception:  # noqa: BLE001
            pass
    _TRACER_PROVIDER = None
    _INITIALIZED = False


def get_tracer(name: str = "agentic.orchestrator") -> Any:
    """Return an OTel tracer, or None when tracing is unavailable."""
    if not otel_enabled():
        return None
    if not _INITIALIZED:
        init_tracing()
    try:
        return trace.get_tracer(name)
    except Exception:  # noqa: BLE001
        return None


def current_span_id() -> Optional[str]:
    """Return the hex span_id of the currently active span, if any."""
    if not otel_enabled():
        return None
    try:
        span = trace.get_current_span()
        ctx = span.get_span_context() if span is not None else None
        if ctx is not None and getattr(ctx, "is_valid", False):
            return format(ctx.span_id, "016x")
    except Exception:  # noqa: BLE001
        pass
    return None


def current_trace_id() -> Optional[str]:
    """Return the hex trace_id of the currently active span, if any."""
    if not otel_enabled():
        return None
    try:
        span = trace.get_current_span()
        ctx = span.get_span_context() if span is not None else None
        if ctx is not None and getattr(ctx, "is_valid", False):
            return format(ctx.trace_id, "032x")
    except Exception:  # noqa: BLE001
        pass
    return None


@contextlib.contextmanager
def start_span(
    name: str,
    *,
    kind: str = "internal",
    attributes: Optional[Dict[str, Any]] = None,
    tracer_name: str = "agentic.orchestrator",
) -> Iterator[Any]:
    """Context manager yielding an active span (or None when disabled).

    Attributes are set on the span; exceptions are recorded and re-raised.
    """
    tracer = get_tracer(tracer_name)
    if tracer is None:
        yield None
        return

    span_kind = trace.SpanKind.INTERNAL
    if kind == "server":
        span_kind = trace.SpanKind.SERVER
    elif kind == "client":
        span_kind = trace.SpanKind.CLIENT
    elif kind == "producer":
        span_kind = trace.SpanKind.PRODUCER
    elif kind == "consumer":
        span_kind = trace.SpanKind.CONSUMER

    with tracer.start_as_current_span(name, kind=span_kind) as span:
        if attributes:
            for key, value in attributes.items():
                if value is not None:
                    try:
                        span.set_attribute(key, value)
                    except Exception:  # noqa: BLE001
                        pass
        try:
            yield span
        except Exception as exc:  # noqa: BLE001
            try:
                span.record_exception(exc)
                span.set_status(trace.Status(trace.StatusCode.ERROR, str(exc)))
            except Exception:  # noqa: BLE001
                pass
            raise


def set_span_attributes(span: Any, attributes: Dict[str, Any]) -> None:
    """Best-effort attribute setter that tolerates a None/disabled span."""
    if span is None:
        return
    for key, value in attributes.items():
        if value is None:
            continue
        try:
            span.set_attribute(key, value)
        except Exception:  # noqa: BLE001
            pass


def extract_token_usage(response: Any) -> Dict[str, int]:
    """Extract token usage from a LangChain AIMessage-like response.

    Checks ``usage_metadata`` first (LangChain v0.2+ canonical field), then
    falls back to provider-specific ``response_metadata`` shapes.
    """
    usage: Dict[str, int] = {}
    if response is None:
        return usage

    meta = getattr(response, "usage_metadata", None)
    if isinstance(meta, dict):
        input_tokens = meta.get("input_tokens")
        output_tokens = meta.get("output_tokens")
        total_tokens = meta.get("total_tokens")
        if input_tokens is not None:
            usage["input_tokens"] = int(input_tokens)
        if output_tokens is not None:
            usage["output_tokens"] = int(output_tokens)
        if total_tokens is not None:
            usage["total_tokens"] = int(total_tokens)
        if usage:
            if "total_tokens" not in usage and "input_tokens" in usage and "output_tokens" in usage:
                usage["total_tokens"] = usage["input_tokens"] + usage["output_tokens"]
            return usage

    resp_meta = getattr(response, "response_metadata", None)
    if isinstance(resp_meta, dict):
        token_usage = resp_meta.get("token_usage") or resp_meta.get("usage") or {}
        if isinstance(token_usage, dict):
            prompt = token_usage.get("prompt_tokens", token_usage.get("input_tokens"))
            completion = token_usage.get("completion_tokens", token_usage.get("output_tokens"))
            total = token_usage.get("total_tokens")
            if prompt is not None:
                usage["input_tokens"] = int(prompt)
            if completion is not None:
                usage["output_tokens"] = int(completion)
            if total is not None:
                usage["total_tokens"] = int(total)
            elif "input_tokens" in usage and "output_tokens" in usage:
                usage["total_tokens"] = usage["input_tokens"] + usage["output_tokens"]
    return usage


def record_token_usage(span: Any, response: Any, *, model: Optional[str] = None) -> Dict[str, int]:
    """Attach token usage + model attributes to ``span`` and return the usage."""
    usage = extract_token_usage(response)
    attrs: Dict[str, Any] = {}
    if model:
        attrs["llm.model"] = model
    if "input_tokens" in usage:
        attrs["llm.usage.input_tokens"] = usage["input_tokens"]
    if "output_tokens" in usage:
        attrs["llm.usage.output_tokens"] = usage["output_tokens"]
    if "total_tokens" in usage:
        attrs["llm.usage.total_tokens"] = usage["total_tokens"]
    set_span_attributes(span, attrs)
    return usage


def resolve_model_name(role: Optional[str] = None, model: Any = None) -> Optional[str]:
    """Best-effort resolution of the model name for a role or model instance."""
    if model is not None:
        for attr in ("model_name", "model", "model_id"):
            value = getattr(model, attr, None)
            if isinstance(value, str) and value:
                return value
    if role:
        try:
            from config import config  # local import to avoid cycles

            role_cfg = config.get_role_config(role)
            return getattr(role_cfg, "model", None)
        except Exception:  # noqa: BLE001
            return None
    return None


def log_agent_event(
    *,
    agent: str,
    stream: str = "orchestrator",
    thread_id: Optional[str] = None,
    span_id: Optional[str] = None,
    conversation_id: Optional[str] = None,
    model: Optional[str] = None,
    response: Any = None,
    input_tokens: Optional[int] = None,
    output_tokens: Optional[int] = None,
    total_tokens: Optional[int] = None,
    command_count: Optional[int] = None,
    diff_lines: Optional[int] = None,
    duration_ms: Optional[float] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> None:
    """Emit a structured agent event through the global telemetry logger.

    Token counts are extracted from ``response`` when not passed explicitly.
    Safe no-op when no telemetry logger is initialized.
    """
    try:
        from telemetry import get_telemetry
    except Exception:  # noqa: BLE001
        return
    logger = get_telemetry()
    if logger is None:
        return
    if response is not None:
        usage = extract_token_usage(response)
        input_tokens = input_tokens if input_tokens is not None else usage.get("input_tokens")
        output_tokens = output_tokens if output_tokens is not None else usage.get("output_tokens")
        total_tokens = total_tokens if total_tokens is not None else usage.get("total_tokens")
    try:
        logger.log_agent_event(
            agent=agent,
            stream=stream,
            thread_id=thread_id,
            span_id=span_id,
            conversation_id=conversation_id,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
            command_count=command_count,
            diff_lines=diff_lines,
            duration_ms=duration_ms,
            extra=extra,
        )
    except Exception:  # noqa: BLE001
        pass


__all__ = [
    "DEFAULT_OTLP_ENDPOINT",
    "DEFAULT_SERVICE_NAME",
    "current_span_id",
    "current_trace_id",
    "extract_token_usage",
    "get_tracer",
    "init_tracing",
    "new_conversation_id",
    "new_thread_id",
    "otel_enabled",
    "record_token_usage",
    "resolve_model_name",
    "set_span_attributes",
    "shutdown_tracing",
    "start_span",
]
