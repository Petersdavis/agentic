"""Backwards-compatible re-exports for telemetry components.

The telemetry implementation is split into single-purpose modules:

* :mod:`logger.telemetry` — abstract :class:`TelemetryLogger` facade
* :mod:`logger.loki` — :class:`LokiTelemetryLogger` concrete backend
* :mod:`logger.sinks` — :class:`LokiSink` transport
* :mod:`logger.tracer` — OpenTelemetry :class:`Tracer`
* :mod:`logger.tokens` — :class:`TokenUsage` and :func:`extract_token_usage`

There is no module-global telemetry singleton; construct a concrete
:class:`~logger.loki.LokiTelemetryLogger` and inject it into pipelines/agents.
"""

from __future__ import annotations

from logger.loki import LokiTelemetryLogger, build_loki_telemetry  # noqa: F401
from logger.sinks import (  # noqa: F401
    DEFAULT_APP_NAME,
    DEFAULT_LOKI_TIMEOUT,
    DEFAULT_LOKI_URL,
    LokiSink,
    TelemetrySink,
)
from logger.telemetry import (  # noqa: F401
    InstrumentedModel,
    TelemetryLogger,
    TelemetryRecord,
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
    "InstrumentedModel",
    "LokiSink",
    "LokiTelemetryLogger",
    "TelemetryLogger",
    "TelemetryRecord",
    "TelemetrySink",
    "TokenUsage",
    "Tracer",
    "build_loki_telemetry",
    "extract_token_usage",
    "otel_enabled",
    "shutdown_tracing",
]
