"""Regression tests for the suite-wide isolation in ``tests/conftest.py``.

These lock in the guarantee that a test can never reach a real telemetry
backend, a real chat model, the embedding service, or the network. Without the
guards, a test that forgets to inject a fake silently pushes records into Loki
(indistinguishable from production logs in Grafana) or hands a live LLM a tool
loop over the working tree.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


def test_resolve_telemetry_never_builds_a_live_loki_logger():
    """An entrypoint that forgets to inject telemetry still stays in memory."""
    from logger.loki import LokiTelemetryLogger
    from pipelines.base import resolve_telemetry

    resolved = resolve_telemetry(default_agent="repo_ingestion")

    assert not isinstance(resolved, LokiTelemetryLogger)
    # It is still a working logger, so lifecycle records are captured, not lost.
    resolved.log("pipeline_complete", agent="repo_ingestion", ok=False)
    assert resolved.events("pipeline_complete")


def test_loki_builder_is_replaced_for_already_imported_modules():
    """Modules that bound the builder by name at import time are patched too."""
    import logger.loki as loki_module

    built = loki_module.build_loki_telemetry()
    assert type(built).__name__ == "RecordingTelemetry"


def test_real_chat_model_cannot_be_constructed():
    from model_factory import ModelConfig, ModelFactory

    with pytest.raises(AssertionError, match="real chat model"):
        ModelFactory(ModelConfig()).create(provider="deepseek", model="deepseek-chat")


def test_dotenv_is_not_loaded_into_the_test_environment(monkeypatch):
    """``create`` must not import real API keys from ``.env``."""
    import model_factory

    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    assert model_factory.load_dotenv() is False
    assert "DEEPSEEK_API_KEY" not in __import__("os").environ


def test_embedding_service_is_unreachable():
    import embedding_client

    with pytest.raises(AssertionError, match="embedding service"):
        embedding_client.default_embedder()("some text")


def test_outbound_sockets_are_blocked():
    import socket

    with pytest.raises(AssertionError, match="network socket"):
        socket.create_connection(("127.0.0.1", 3100), timeout=1)


def test_telemetry_fixture_records_in_memory(telemetry):
    telemetry.log("llm_request", agent="worker_agent", project="p1", total_tokens=3)
    assert telemetry.events("llm_request")[0]["total_tokens"] == 3


def test_fake_embedder_is_deterministic(fake_embedder):
    first = fake_embedder("hello")
    assert first == fake_embedder("hello")
    assert first != fake_embedder("goodbye")
