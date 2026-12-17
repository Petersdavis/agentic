"""OpenTelemetry tracing component.

Owns OTel tracer-provider configuration and span creation behind a small
injectable :class:`Tracer` class. Every method is best-effort: tracing failures
never break the application.
"""

from __future__ import annotations

import contextlib
import os
import threading
from typing import Any, Dict, Iterator, Optional

try:  # pragma: no cover - import guard exercised indirectly
    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import (
        OTLPSpanExporter,
    )
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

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

_PROVIDER_LOCK = threading.Lock()
_PROVIDER_INITIALIZED = False
_PROVIDER: Any = None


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

    def current_trace_id(self) -> Optional[str]:
        if not self.enabled:
            return None
        try:
            span = trace.get_current_span()
            ctx = span.get_span_context() if span is not None else None
            if ctx is not None and getattr(ctx, "is_valid", False):
                return format(ctx.trace_id, "032x")
        except Exception:  # noqa: BLE001
            pass
        return None

    def current_span_id(self) -> Optional[str]:
        if not self.enabled:
            return None
        try:
            span = trace.get_current_span()
            ctx = span.get_span_context() if span is not None else None
            if ctx is not None and getattr(ctx, "is_valid", False):
                return format(ctx.span_id, "016x")
        except Exception:  # noqa: BLE001
            pass
        return None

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
        """Shut down the global tracer provider (best-effort)."""
        shutdown_tracing()
