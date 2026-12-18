"""OpenTelemetry tracing component.

Owns OTel tracer-provider configuration and span creation behind a small
injectable :class:`Tracer` class. Every method is best-effort: tracing failures
never break the application.
"""

from __future__ import annotations

import contextlib
import os
import threading
import uuid
from typing import Any, Dict, Iterator, Optional

try:  # pragma: no cover - import guard exercised indirectly
    from opentelemetry import context as otel_context
    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import (
        OTLPSpanExporter,
    )
    from opentelemetry.propagate import extract, inject
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    _OTEL_AVAILABLE = True
except Exception:  # noqa: BLE001 - any import failure => no-op mode
    otel_context = None  # type: ignore[assignment]
    trace = None  # type: ignore[assignment]
    extract = None  # type: ignore[assignment]
    inject = None  # type: ignore[assignment]
    Resource = None  # type: ignore[assignment]
    TracerProvider = None  # type: ignore[assignment]
    BatchSpanProcessor = None  # type: ignore[assignment]
    OTLPSpanExporter = None  # type: ignore[assignment]
    _OTEL_AVAILABLE = False


DEFAULT_OTLP_ENDPOINT = "http://127.0.0.1:4317"
DEFAULT_SERVICE_NAME = "agentic-orchestrator"

#: W3C trace context header exported to child processes.
TRACEPARENT_ENV = "TRACEPARENT"
TRACESTATE_ENV = "TRACESTATE"

_PROVIDER_LOCK = threading.Lock()
_PROVIDER_INITIALIZED = False
_PROVIDER: Any = None

_ROOT_LOCK = threading.Lock()
_ROOT_CM: Optional[Any] = None
_ROOT_TOKEN: Optional[Any] = None
_ROOT_SPAN_ID: Optional[str] = None


def reset_trace_context() -> None:
    """Detach and clear the process root span (used by tests and shutdown)."""
    global _ROOT_CM, _ROOT_TOKEN, _ROOT_SPAN_ID
    with _ROOT_LOCK:
        root_cm, root_token = _ROOT_CM, _ROOT_TOKEN
        _ROOT_CM = None
        _ROOT_TOKEN = None
        _ROOT_SPAN_ID = None
    if root_cm is not None:
        try:
            root_cm.__exit__(None, None, None)
        except Exception:  # noqa: BLE001
            pass
    if root_token is not None:
        try:
            otel_context.detach(root_token)
        except Exception:  # noqa: BLE001
            pass
    os.environ.pop(TRACEPARENT_ENV, None)
    os.environ.pop(TRACESTATE_ENV, None)


def trace_id_from_traceparent(value: Optional[str]) -> Optional[str]:
    """Parse a 32-hex trace id out of a W3C ``traceparent`` header."""
    if not value:
        return None
    parts = value.strip().split("-")
    if len(parts) < 4:
        return None
    trace_id = parts[1].lower()
    if len(trace_id) != 32 or trace_id == "0" * 32:
        return None
    if any(character not in "0123456789abcdef" for character in trace_id):
        return None
    return trace_id


def span_id_from_traceparent(value: Optional[str]) -> Optional[str]:
    """Parse a 16-hex parent span id out of a W3C ``traceparent`` header."""
    if not value:
        return None
    parts = value.strip().split("-")
    if len(parts) < 4:
        return None
    span_id = parts[2].lower()
    if len(span_id) != 16 or span_id == "0" * 16:
        return None
    if any(character not in "0123456789abcdef" for character in span_id):
        return None
    return span_id


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off", ""}


def otel_enabled() -> bool:
    """Return True when tracing is available and not explicitly disabled."""
    return _OTEL_AVAILABLE and _env_flag("AGENTIC_OTEL_ENABLED", True)


def _configure_global_provider(
    endpoint: str, service_name: str
) -> Any:
    """Configure the process-wide OTel tracer provider exactly once."""
    global _PROVIDER, _PROVIDER_INITIALIZED
    with _PROVIDER_LOCK:
        if _PROVIDER_INITIALIZED:
            return _PROVIDER
        try:
            resource = Resource.create({"service.name": service_name})
            provider = TracerProvider(resource=resource)
            exporter = OTLPSpanExporter(endpoint=endpoint, insecure=True)
            provider.add_span_processor(BatchSpanProcessor(exporter))
            trace.set_tracer_provider(provider)
            _PROVIDER = provider
            _PROVIDER_INITIALIZED = True
        except Exception:  # noqa: BLE001 - never break the app on tracing setup
            _PROVIDER = None
            _PROVIDER_INITIALIZED = False
        return _PROVIDER


def shutdown_tracing() -> None:
    """Flush and shut down the global tracer provider (best-effort)."""
    global _PROVIDER, _PROVIDER_INITIALIZED
    with _PROVIDER_LOCK:
        provider = _PROVIDER
        _PROVIDER = None
        _PROVIDER_INITIALIZED = False
    if provider is not None:
        try:
            provider.shutdown()
        except Exception:  # noqa: BLE001
            pass


class Tracer:
    """Injectable OTel tracing facade."""

    def __init__(
        self,
        *,
        service_name: str = DEFAULT_SERVICE_NAME,
        endpoint: Optional[str] = None,
        tracer_name: str = "agentic.orchestrator",
        enabled: Optional[bool] = None,
    ) -> None:
        self._service_name = service_name
        self._endpoint = (
            endpoint
            or os.environ.get("AGENTIC_OTEL_ENDPOINT", DEFAULT_OTLP_ENDPOINT)
        )
        self._tracer_name = tracer_name
        self._enabled = otel_enabled() if enabled is None else bool(enabled)

    @property
    def enabled(self) -> bool:
        return self._enabled and _OTEL_AVAILABLE

    def get_tracer(self) -> Any:
        """Return an OTel tracer, or ``None`` when tracing is unavailable."""
        if not self.enabled:
            return None
        _configure_global_provider(self._endpoint, self._service_name)
        try:
            return trace.get_tracer(self._tracer_name)
        except Exception:  # noqa: BLE001
            return None

    def ensure_trace_id(self) -> str:
        """Ensure one process-wide trace id and export it for child processes.

        Joins an inherited W3C ``TRACEPARENT`` when present; otherwise starts a
        new root span. Outside OTel the same propagation header is synthesized
        so child processes still share the trace id. The root span is global so
        every logger in the process shares one ``trace_id``.
        """
        global _ROOT_CM, _ROOT_TOKEN, _ROOT_SPAN_ID
        if self.enabled and _ROOT_CM is None and _ROOT_SPAN_ID is None:
            tracer = self.get_tracer()
            if tracer is not None:
                with _ROOT_LOCK:
                    if _ROOT_CM is None and _ROOT_SPAN_ID is None:
                        try:
                            carrier: Dict[str, str] = {}
                            if os.environ.get(TRACEPARENT_ENV):
                                carrier["traceparent"] = os.environ[TRACEPARENT_ENV]
                            if os.environ.get(TRACESTATE_ENV):
                                carrier["tracestate"] = os.environ[TRACESTATE_ENV]
                            parent_ctx = (
                                extract(carrier) if carrier else None
                            )
                            if parent_ctx is not None and trace.get_current_span(
                                parent_ctx
                            ).get_span_context().is_valid:
                                _ROOT_TOKEN = otel_context.attach(parent_ctx)
                            _ROOT_CM = tracer.start_as_current_span("agentic.trace")
                            _ROOT_CM.__enter__()
                            root_ctx = trace.get_current_span().get_span_context()
                            if getattr(root_ctx, "is_valid", False):
                                _ROOT_SPAN_ID = format(root_ctx.span_id, "016x")
                            out: Dict[str, Any] = {}
                            inject(out)
                            if out.get("traceparent"):
                                os.environ[TRACEPARENT_ENV] = str(out["traceparent"])
                            if out.get("tracestate"):
                                os.environ[TRACESTATE_ENV] = str(out["tracestate"])
                        except Exception:  # noqa: BLE001 - tracing must never break callers
                            _ROOT_CM = None
                            _ROOT_SPAN_ID = None

        if trace_id_from_traceparent(os.environ.get(TRACEPARENT_ENV)) is None:
            trace_id = uuid.uuid4().hex
            span_id = uuid.uuid4().hex[:16]
            os.environ[TRACEPARENT_ENV] = f"00-{trace_id}-{span_id}-01"
            with _ROOT_LOCK:
                if _ROOT_SPAN_ID is None:
                    _ROOT_SPAN_ID = span_id
        elif _ROOT_SPAN_ID is None:
            with _ROOT_LOCK:
                if _ROOT_SPAN_ID is None:
                    _ROOT_SPAN_ID = span_id_from_traceparent(
                        os.environ.get(TRACEPARENT_ENV)
                    )

        return self.current_trace_id() or ""

    def current_trace_id(self) -> Optional[str]:
        if self.enabled:
            try:
                span = trace.get_current_span()
                ctx = span.get_span_context() if span is not None else None
                if ctx is not None and getattr(ctx, "is_valid", False):
                    return format(ctx.trace_id, "032x")
            except Exception:  # noqa: BLE001
                pass
        return trace_id_from_traceparent(os.environ.get(TRACEPARENT_ENV))

    def current_span_id(self) -> Optional[str]:
        """Return the active OTel span id, falling back to this process span."""
        if self.enabled:
            try:
                span = trace.get_current_span()
                ctx = span.get_span_context() if span is not None else None
                if ctx is not None and getattr(ctx, "is_valid", False):
                    return format(ctx.span_id, "016x")
            except Exception:  # noqa: BLE001
                pass
        if _ROOT_SPAN_ID:
            return _ROOT_SPAN_ID
        return span_id_from_traceparent(os.environ.get(TRACEPARENT_ENV))

    def span(
        self,
        name: str,
        *,
        kind: str = "internal",
        attributes: Optional[Dict[str, Any]] = None,
    ) -> contextlib.AbstractContextManager:
        """Return a context manager yielding an active span (or ``None``)."""
        tracer = self.get_tracer()
        if tracer is None:
            return contextlib.nullcontext(None)
        return self._start_span(tracer, name, kind, attributes)

    @contextlib.contextmanager
    def _start_span(
        self,
        tracer: Any,
        name: str,
        kind: str,
        attributes: Optional[Dict[str, Any]],
    ) -> Iterator[Any]:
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
            self.set_attributes(span, attributes or {})
            try:
                yield span
            except Exception as exc:  # noqa: BLE001
                try:
                    span.record_exception(exc)
                    span.set_status(
                        trace.Status(trace.StatusCode.ERROR, str(exc))
                    )
                except Exception:  # noqa: BLE001
                    pass
                raise

    @staticmethod
    def set_attributes(span: Any, attributes: Dict[str, Any]) -> None:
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

    def shutdown(self) -> None:
        """Detach the root trace context and shut down the provider."""
        reset_trace_context()
        shutdown_tracing()
