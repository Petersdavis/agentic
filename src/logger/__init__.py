"""Telemetry package: tracer, metrics, Loki sink/client, token accounting, and facade."""

from .loki import LokiTelemetryLogger, build_loki_telemetry
from .metrics import MetricsRecorder, shutdown_metrics
from .sinks import (
    DEFAULT_APP_NAME,
    DEFAULT_LOKI_TIMEOUT,
    DEFAULT_LOKI_URL,
    LokiSink,
    TelemetrySink,
)
from .telemetry import (
    DEFAULT_PROMPT_CHAR_LIMIT,
    DEFAULT_RESPONSE_CHAR_LIMIT,
    InstrumentedModel,
    TelemetryLogger,
    TelemetryRecord,
    model_identity,
    new_conversation_id,
)
from .tokens import TokenUsage, extract_token_usage
from .tracer import (
    DEFAULT_OTLP_ENDPOINT,
    DEFAULT_SERVICE_NAME,
    TRACEPARENT_ENV,
    Tracer,
    otel_enabled,
    shutdown_tracing,
    span_id_from_traceparent,
    trace_id_from_traceparent,
)

__all__ = [
    "DEFAULT_APP_NAME",
    "DEFAULT_LOKI_TIMEOUT",
    "DEFAULT_LOKI_URL",
    "DEFAULT_OTLP_ENDPOINT",
    "DEFAULT_PROMPT_CHAR_LIMIT",
    "DEFAULT_RESPONSE_CHAR_LIMIT",
    "DEFAULT_SERVICE_NAME",
    "InstrumentedModel",
    "LokiSink",
    "LokiTelemetryLogger",
    "MetricsRecorder",
    "TRACEPARENT_ENV",
    "TelemetryLogger",
    "TelemetryRecord",
    "TelemetrySink",
    "TokenUsage",
    "Tracer",
    "build_loki_telemetry",
    "extract_token_usage",
    "model_identity",
    "new_conversation_id",
    "otel_enabled",
    "shutdown_metrics",
    "shutdown_tracing",
    "span_id_from_traceparent",
    "trace_id_from_traceparent",
]
