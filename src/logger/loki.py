"""Concrete Loki-backed telemetry logger."""

from __future__ import annotations

from typing import Optional

from logger.sinks import LokiSink
from logger.telemetry import TelemetryLogger, TelemetryRecord


class LokiTelemetryLogger(TelemetryLogger):
    """Telemetry logger that pushes every record to Loki."""

    def __init__(
        self,
        loki_url: Optional[str] = None,
        **kwargs,
    ) -> None:
        self._sink = LokiSink(loki_url)
        super().__init__(**kwargs)

    def emit(self, record: TelemetryRecord) -> bool:
        return self._sink.emit(record)


def build_loki_telemetry(
    loki_url: Optional[str] = None,
    **kwargs,
) -> LokiTelemetryLogger:
    """Build a Loki telemetry logger for entrypoints that do not inject one."""
    return LokiTelemetryLogger(loki_url=loki_url, **kwargs)


__all__ = ["LokiTelemetryLogger", "build_loki_telemetry"]
