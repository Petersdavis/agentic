"""Backwards-compatible re-exports for telemetry components.

The telemetry implementation is split into single-purpose modules:

* :mod:`logger.telemetry` — :class:`TelemetryLogger` facade and LLM request capture
* :mod:`logger.tracer` — OpenTelemetry :class:`Tracer`
* :mod:`logger.sinks` — :class:`LokiSink`, :class:`FileSink`, :class:`FallbackSink`
* :mod:`logger.tokens` — :class:`TokenUsage` and :func:`extract_token_usage`

There is no module-global telemetry singleton; construct a
:class:`~logger.telemetry.TelemetryLogger` and inject it into pipelines/agents.
"""

from __future__ import annotations

from logger.sinks import (  # noqa: F401
    DEFAULT_APP_NAME,
    DEFAULT_LOKI_TIMEOUT,
    DEFAULT_LOKI_URL,
    FallbackSink,
    FileSink,
    LokiSink,
    TelemetrySink,
)
from logger.telemetry import (  # noqa: F401
    InstrumentedModel,
    TelemetryLogger,
    TelemetryRecord,
    build_telemetry,
)
from logger.tokens import TokenUsage, extract_token_usage  # noqa: F401
from logger.tracer import (  # noqa: F401
    DEFAULT_OTLP_ENDPOINT,
    DEFAULT_SERVICE_NAME,
    Tracer,
    otel_enabled,
    shutdown_tracing,
)

__all__ = [
    "DEFAULT_APP_NAME",
    "DEFAULT_LOKI_TIMEOUT",
    "DEFAULT_LOKI_URL",
    "DEFAULT_OTLP_ENDPOINT",
    "DEFAULT_SERVICE_NAME",
    "FallbackSink",
    "FileSink",
    "InstrumentedModel",
    "LokiSink",
    "TelemetryLogger",
    "TelemetryRecord",
    "TelemetrySink",
    "TokenUsage",
    "Tracer",
    "build_telemetry",
    "extract_token_usage",
    "otel_enabled",
    "shutdown_tracing",
]
