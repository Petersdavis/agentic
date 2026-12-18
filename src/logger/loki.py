"""Concrete Loki-backed telemetry logger."""

from __future__ import annotations

from typing import Any, Optional

from logger.metrics import MetricsRecorder
from logger.sinks import LokiSink
from logger.telemetry import TelemetryLogger, TelemetryRecord


class LokiTelemetryLogger(TelemetryLogger):
    """Telemetry logger that pushes logs to Loki and metrics over OTLP."""

    def __init__(
        self,
        loki_url: Optional[str] = None,
        *,
        metrics: Optional[MetricsRecorder] = None,
        **kwargs,
    ) -> None:
        self._sink = LokiSink(loki_url)
        super().__init__(
            metrics=metrics if metrics is not None else MetricsRecorder(),
            **kwargs,
        )

    def emit(self, record: TelemetryRecord) -> bool:
        return self._sink.emit(record)


def build_loki_telemetry(
    loki_url: Optional[str] = None,
    *,
    metrics: Optional[MetricsRecorder] = None,
    **kwargs,
) -> LokiTelemetryLogger:
    """Build a Loki telemetry logger for entrypoints that do not inject one."""
    return LokiTelemetryLogger(loki_url=loki_url, metrics=metrics, **kwargs)


__all__ = ["LokiTelemetryLogger", "build_loki_telemetry"]
