"""OpenTelemetry metrics for LLM token usage and request latency.

Metrics are emitted over OTLP and routed by Alloy into Mimir, so token and
latency questions can be answered with PromQL instead of log scans. Attributes
stay low-cardinality (agent, model, provider, stream, project) so series counts
remain bounded.
"""

from __future__ import annotations

import os
import threading
from typing import Any, Dict, Optional

from logger.tracer import DEFAULT_OTLP_ENDPOINT, DEFAULT_SERVICE_NAME, otel_enabled

try:  # pragma: no cover - import guard exercised indirectly
    from opentelemetry import metrics as otel_metrics
    from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import (
        OTLPMetricExporter,
    )
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader

    _METRICS_AVAILABLE = True
except Exception:  # noqa: BLE001 - any import failure => no-op mode
    otel_metrics = None  # type: ignore[assignment]
    OTLPMetricExporter = None  # type: ignore[assignment]
    MeterProvider = None  # type: ignore[assignment]
    PeriodicExportingMetricReader = None  # type: ignore[assignment]
    _METRICS_AVAILABLE = False

DEFAULT_METRICS_EXPORT_INTERVAL_MS = 15_000

_METER_PROVIDER_LOCK = threading.Lock()
_METER_PROVIDER_INITIALIZED = False
_METER_PROVIDER: Any = None


def _configure_global_meter_provider(endpoint: str, service_name: str) -> Any:
    """Configure the process-wide OTel meter provider exactly once."""
    global _METER_PROVIDER, _METER_PROVIDER_INITIALIZED
    with _METER_PROVIDER_LOCK:
        if _METER_PROVIDER_INITIALIZED:
            return _METER_PROVIDER
        try:
            exporter = OTLPMetricExporter(endpoint=endpoint, insecure=True)
            reader = PeriodicExportingMetricReader(
                exporter,
                export_interval_millis=DEFAULT_METRICS_EXPORT_INTERVAL_MS,
            )
            provider = MeterProvider(metric_readers=[reader])
            provider._agentic_service_name = service_name
            otel_metrics.set_meter_provider(provider)
            _METER_PROVIDER = provider
            _METER_PROVIDER_INITIALIZED = True
        except Exception:  # noqa: BLE001 - never break the app on metrics setup
            _METER_PROVIDER = None
            _METER_PROVIDER_INITIALIZED = False
        return _METER_PROVIDER


def shutdown_metrics() -> None:
    """Flush and shut down the global meter provider (best-effort)."""
    global _METER_PROVIDER, _METER_PROVIDER_INITIALIZED
    with _METER_PROVIDER_LOCK:
        provider = _METER_PROVIDER
        _METER_PROVIDER = None
        _METER_PROVIDER_INITIALIZED = False
    if provider is not None:
        try:
            provider.shutdown()
        except Exception:  # noqa: BLE001
            pass


class MetricsRecorder:
    """Records LLM token and latency metrics on an injectable OTel meter."""

    def __init__(
        self,
        *,
        meter: Any = None,
        endpoint: Optional[str] = None,
        service_name: str = DEFAULT_SERVICE_NAME,
        enabled: Optional[bool] = None,
    ) -> None:
        self._meter = meter
        self._endpoint = endpoint or os.environ.get(
            "AGENTIC_OTEL_ENDPOINT", DEFAULT_OTLP_ENDPOINT
        )
        self._service_name = service_name
        self._enabled = otel_enabled() if enabled is None else bool(enabled)
        self._instruments: Optional[Dict[str, Any]] = None

    @property
    def enabled(self) -> bool:
        return self._enabled and (self._meter is not None or _METRICS_AVAILABLE)

    def _get_meter(self) -> Any:
        if self._meter is not None:
            return self._meter
        if not self.enabled:
            return None
        _configure_global_meter_provider(self._endpoint, self._service_name)
        try:
            self._meter = otel_metrics.get_meter("agentic.telemetry")
        except Exception:  # noqa: BLE001
            self._meter = None
        return self._meter

    def _get_instruments(self) -> Optional[Dict[str, Any]]:
        if self._instruments is not None:
            return self._instruments
        meter = self._get_meter()
        if meter is None:
            return None
        try:
            self._instruments = {
                "tokens": meter.create_counter(
                    "llm.tokens",
                    unit="{token}",
                    description="LLM token usage by token type",
                ),
                "duration": meter.create_histogram(
                    "llm.request.duration",
                    unit="s",
                    description="LLM request latency",
                ),
                "requests": meter.create_counter(
                    "llm.request.count",
                    unit="{request}",
                    description="LLM request outcomes",
                ),
            }
        except Exception:  # noqa: BLE001
            self._instruments = None
        return self._instruments

    def record_llm_request(
        self,
        *,
        agent: str,
        model: Optional[str] = None,
        provider: Optional[str] = None,
        stream: Optional[str] = None,
        project: Optional[str] = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cached_tokens: int = 0,
        duration_ms: Optional[float] = None,
        status: str = "ok",
    ) -> None:
        """Record token counts, latency, and outcome for one LLM request."""
        try:
            instruments = self._get_instruments()
            if instruments is None:
                return
            base: Dict[str, Any] = {"agent.name": agent or "unknown"}
            if model:
                base["gen_ai.request.model"] = str(model)
            if provider:
                base["gen_ai.system"] = str(provider)
            if stream:
                base["stream"] = str(stream)
            if project:
                base["project"] = str(project)
            for token_type, value in (
                ("input", input_tokens),
                ("output", output_tokens),
                ("cached", cached_tokens),
            ):
                if value:
                    instruments["tokens"].add(
                        int(value),
                        {**base, "gen_ai.token.type": token_type},
                    )
            if duration_ms is not None:
                instruments["duration"].record(float(duration_ms) / 1000.0, base)
            instruments["requests"].add(1, {**base, "status": status})
        except Exception:  # noqa: BLE001 - metrics must never break callers
            return


__all__ = [
    "DEFAULT_METRICS_EXPORT_INTERVAL_MS",
    "MetricsRecorder",
    "shutdown_metrics",
]
