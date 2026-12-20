"""Shared pytest fixtures.

Every outbound side effect is injected by the caller, never picked up from the
environment. Three things go wrong when a test falls through to a real default:

* **Telemetry.** An entrypoint called without an injected logger falls through to
  ``resolve_telemetry`` -> ``build_loki_telemetry``, which builds a real
  ``LokiTelemetryLogger``: records are POSTed to Loki (``127.0.0.1:3100``) and
  spans/metrics to the OTLP collector (``127.0.0.1:4317``). Those records are
  indistinguishable from production traffic in Grafana.
* **Chat models.** ``ModelFactory.create`` reads ``.env`` (real API keys) and
  builds a live ``ChatOpenAI``/``ChatAnthropic``. A real model mid-test does not
  know it is in a test: it can spend tokens and, through a tool-calling loop,
  invoke real tools against the working tree.
* **Embeddings.** ``default_embedder`` POSTs to the local ``vector_encoding``
  service (``127.0.0.1:8080``), which loads a real model.

So this module makes the safe path the default for the whole suite:

* ``telemetry`` - an in-memory logger for tests to inject explicitly.
* ``fake_embedder`` - a deterministic in-memory embedder for tests to inject.
* ``_isolated_runtime`` (autouse) - swaps the Loki builder for the in-memory
  logger, turns OTel export off, no-ops ``.env`` loading, and fails the test
  loudly if anything still tries to build a real model, embed, or open a socket.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import embedding_client  # noqa: E402
import logger as logger_package  # noqa: E402
import logger.loki as loki_module  # noqa: E402
import logger.sinks as sinks_module  # noqa: E402
import model_factory  # noqa: E402
from logger.sinks import TelemetrySink  # noqa: E402
from logger.telemetry import TelemetryLogger  # noqa: E402

#: Modules that bind ``build_loki_telemetry`` by name at import time, so
#: patching ``logger.loki`` alone would not reach them.
_LOKI_BUILDER_IMPORTERS = (
    "pipelines.base",
    "exec_agent",
    "orchestrator_agent",
    "main",
)


class RecordingSink(TelemetrySink):
    """Collects emitted records in memory instead of pushing them anywhere."""

    def __init__(self) -> None:
        self.records: List[Dict[str, Any]] = []

    def emit(self, record: Dict[str, Any]) -> bool:
        self.records.append(record)
        return True

    def events(self, name: str) -> List[Dict[str, Any]]:
        return [record for record in self.records if record.get("event") == name]


class RecordingTelemetry(TelemetryLogger):
    """In-memory telemetry logger for tests."""

    def __init__(self, sink: RecordingSink | None = None, **kwargs: Any) -> None:
        self.sink = sink or RecordingSink()
        kwargs.setdefault("enabled", True)
        super().__init__(**kwargs)

    def emit(self, record: Dict[str, Any]) -> bool:
        return self.sink.emit(record)

    def events(self, name: str) -> List[Dict[str, Any]]:
        return self.sink.events(name)

    @property
    def records(self) -> List[Dict[str, Any]]:
        return self.sink.records


@pytest.fixture
def telemetry() -> RecordingTelemetry:
    """In-memory telemetry logger for a single test."""
    return RecordingTelemetry()


@pytest.fixture
def fake_embedder():
    """Deterministic in-memory embedder: no HTTP, no model.

    Returns a fixed-length unit-ish vector derived from the text, so memory
    rows still get distinct, reproducible embeddings inside tests.
    """
    dimensions = 8

    def _embed(text: str) -> List[float]:
        seed = abs(hash(str(text))) % 9973
        return [((seed + index) % 97) / 97.0 for index in range(dimensions)]

    return _embed


@pytest.fixture(autouse=True)
def _isolated_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep every test off Loki, off the OTLP collector, and off real models."""
    # Stops the tracer and metrics exporters at the source (both read this flag
    # lazily), and drops trace context inherited from a parent process.
    monkeypatch.setenv("AGENTIC_OTEL_ENABLED", "false")
    monkeypatch.delenv("TRACEPARENT", raising=False)
    monkeypatch.delenv("TRACESTATE", raising=False)
    # Drop an inherited run/project context too. A shell that exported
    # AGENTIC_PROJECT_ID (or ran a CLI session that did) makes tool results
    # carry an `env_project=` header, which breaks the exact-equality
    # assertions in tests/test_cli_tools_streaming.py - a test must not depend
    # on what the parent process happened to export. Tests that need a context
    # set it themselves.
    for _key in (
        "AGENTIC_PROJECT_ID",
        "AGENTIC_PROJECT_ROOT",
        "AGENTIC_PLAN_ID",
        "AGENTIC_RUN_ID",
        "AGENTIC_PARENT_RUN_ID",
    ):
        monkeypatch.delenv(_key, raising=False)

    def _build_in_memory(*args: Any, **kwargs: Any) -> RecordingTelemetry:
        # Honour an explicit ``enabled=False`` so callers that opt out keep
        # that behaviour; everything else records in memory.
        return RecordingTelemetry(enabled=bool(kwargs.get("enabled", True)))

    monkeypatch.setattr(loki_module, "build_loki_telemetry", _build_in_memory)
    monkeypatch.setattr(
        logger_package, "build_loki_telemetry", _build_in_memory, raising=False
    )
    for module_name in _LOKI_BUILDER_IMPORTERS:
        module = sys.modules.get(module_name)
        if module is not None and hasattr(module, "build_loki_telemetry"):
            monkeypatch.setattr(module, "build_loki_telemetry", _build_in_memory)

    def _blocked_urlopen(request: Any, timeout: Any = None) -> Any:
        url = getattr(request, "full_url", request)
        raise AssertionError(
            f"test attempted a live telemetry HTTP call to {url}; inject the "
            "`telemetry` fixture instead of letting a logger reach the network"
        )

    # Catches a logger that bypasses build_loki_telemetry and constructs a
    # LokiSink directly. Tests that exercise LokiSink patch urlopen themselves,
    # which overrides this guard.
    monkeypatch.setattr(sinks_module, "urlopen", _blocked_urlopen)

    # --- chat models -------------------------------------------------
    # ``create`` calls load_dotenv() first, which would import the real API
    # keys from .env into os.environ for the rest of the session.
    monkeypatch.setattr(model_factory, "load_dotenv", lambda *a, **k: False)

    def _blocked_build(provider: str, model: str, temperature: float) -> Any:
        raise AssertionError(
            "test tried to build a real chat model "
            f"(provider={provider!r}, model={model!r}). A live LLM inside a test "
            "does not know it is in a test: it can spend tokens and invoke real "
            "tools. Inject a fake model instead (model=FakeModel() / "
            "model=UsageModel())."
        )

    monkeypatch.setattr(
        model_factory.ModelFactory, "_build", staticmethod(_blocked_build)
    )

    # --- embeddings --------------------------------------------------
    def _blocked_embed(request: Any, timeout: Any = None) -> Any:
        url = getattr(request, "full_url", request)
        raise AssertionError(
            f"test tried to reach the embedding service at {url}. Inject the "
            "`fake_embedder` fixture (or pass embedder=...) instead of letting "
            "default_embedder load a real model."
        )

    monkeypatch.setattr(embedding_client, "urlopen", _blocked_embed)

    # --- sockets -----------------------------------------------------
    # Safety net for any path not covered above: no test may open an outbound
    # connection. Tests that need HTTP patch urlopen in their own module, which
    # bypasses the socket entirely.
    import socket as socket_module

    def _blocked_connect(self: Any, address: Any) -> Any:
        raise AssertionError(
            f"test opened a network socket to {address!r}; tests must not make "
            "live network calls (inject a fake client/fixture instead)"
        )

    monkeypatch.setattr(socket_module.socket, "connect", _blocked_connect)
