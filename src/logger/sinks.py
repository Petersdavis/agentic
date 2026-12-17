"""Structured telemetry sinks.

A sink accepts a single telemetry record and emits it somewhere. All sinks are
best-effort and never raise into caller code.

* :class:`LokiSink` pushes structured JSON lines to Loki with the labels
  required by the SPEC (``app``, ``component``, ``agent``, ``service_name``,
  ``project``) plus trace correlation metadata.
* :class:`FileSink` writes JSONL records to a local file as a fallback when
  Loki is unavailable.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

DEFAULT_APP_NAME = "agentic"
DEFAULT_LOKI_URL = "http://127.0.0.1:3100"
DEFAULT_LOKI_TIMEOUT = 1.5

#: Labels that Loki indexes. Everything else travels in the record body.
LOKI_LABEL_KEYS = (
    "app",
    "component",
    "agent",
    "service_name",
    "project",
)


class TelemetrySink:
    """Protocol-like base for telemetry sinks."""

    def emit(self, record: Dict[str, Any]) -> bool:  # pragma: no cover - abstract
        raise NotImplementedError


class LokiSink(TelemetrySink):
    """Push structured records to Loki's HTTP push API."""

    def __init__(
        self,
        loki_url: Optional[str] = None,
        *,
        timeout: float = DEFAULT_LOKI_TIMEOUT,
        app: str = DEFAULT_APP_NAME,
        component: str = "agentic",
    ) -> None:
        self._loki_url = (loki_url or DEFAULT_LOKI_URL).rstrip("/")
        self._timeout = timeout
        self._app = app
        self._component = component
        self._available: Optional[bool] = None
        self._lock = threading.Lock()

    @property
    def push_url(self) -> str:
        return f"{self._loki_url}/loki/api/v1/push"

    @property
    def ready_url(self) -> str:
        return f"{self._loki_url}/ready"

    def _check_available(self) -> bool:
        with self._lock:
            if self._available is not None:
                return self._available
        available = False
        try:
            with urlopen(
                Request(self.ready_url, method="GET"), timeout=self._timeout
            ) as response:
                available = 200 <= getattr(response, "status", 200) < 300
        except (HTTPError, URLError, TimeoutError, OSError):
            available = False
        with self._lock:
            self._available = available
        return available

    def _reset_available(self) -> None:
        with self._lock:
            self._available = None

    @staticmethod
    def _labels_for(record: Dict[str, Any], app: str, component: str) -> Dict[str, str]:
        labels: Dict[str, str] = {
            "app": str(record.get("app") or app),
            "component": str(record.get("component") or component),
        }
        for key in ("agent", "service_name", "project"):
            value = record.get(key)
            if value:
                labels[key] = str(value)
        return labels

    def emit(self, record: Dict[str, Any]) -> bool:
        if not self._check_available():
            return False
        labels = self._labels_for(record, self._app, self._component)
        body = {
            key: value
            for key, value in record.items()
            if key not in LOKI_LABEL_KEYS and value is not None
        }
        line = json.dumps(body, separators=(",", ":"), default=str)
        payload = {
            "streams": [
                {
                    "stream": labels,
                    "values": [[str(time.time_ns()), line]],
                }
            ]
        }
        data = json.dumps(payload, separators=(",", ":"), default=str).encode("utf-8")
        request = Request(
            self.push_url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=self._timeout):
                return True
        except (HTTPError, URLError, TimeoutError, OSError):
            self._reset_available()
            return False


class FileSink(TelemetrySink):
    """Append structured JSONL records to a local file (fallback sink)."""

    def __init__(self, path: Path | str) -> None:
        self._path = Path(path)
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        return self._path

    def emit(self, record: Dict[str, Any]) -> bool:
        line = json.dumps(record, separators=(",", ":"), default=str)
        try:
            with self._lock:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                with open(self._path, "a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
                    handle.flush()
            return True
        except OSError:
            return False


class FallbackSink(TelemetrySink):
    """Emit to the first sink that succeeds (for example Loki, then a file)."""

    def __init__(self, *sinks: TelemetrySink) -> None:
        self._sinks = list(sinks)

    def emit(self, record: Dict[str, Any]) -> bool:
        for sink in self._sinks:
            if sink.emit(record):
                return True
        return False
