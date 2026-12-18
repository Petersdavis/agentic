"""Tests for the shared model configuration and factory."""

from __future__ import annotations

import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from model_factory import (  # noqa: E402
    ModelBacked,
    ModelConfig,
    ModelFactory,
    default_model_name,
)


def test_default_model_name_falls_back_to_deepseek_flash():
    assert default_model_name("anthropic") == "claude-3-5-sonnet-latest"
    assert default_model_name("unknown") == "deepseek-flash"


def test_model_config_resolve_uses_provider_default(monkeypatch):
    monkeypatch.delenv("TEST_PROVIDER", raising=False)
    monkeypatch.delenv("TEST_MODEL", raising=False)
    config = ModelConfig(
        provider_env=("TEST_PROVIDER",),
        model_env=("TEST_MODEL",),
        provider="deepseek",
    )
    assert config.resolve() == ("deepseek", "deepseek-flash")


def test_model_config_resolve_explicit_wins_over_env(monkeypatch):
    monkeypatch.setenv("TEST_PROVIDER", "gemini")
    monkeypatch.setenv("TEST_MODEL", "gemini-2.0-flash")
    config = ModelConfig(
        provider_env=("TEST_PROVIDER",),
        model_env=("TEST_MODEL",),
        provider="deepseek",
        model="deepseek-flash",
    )
    assert config.resolve() == ("deepseek", "deepseek-flash")


def test_model_config_resolve_prefers_env_over_default_provider(monkeypatch):
    monkeypatch.setenv("TEST_PROVIDER", "gemini")
    monkeypatch.setenv("TEST_MODEL", "gemini-2.0-flash")
    config = ModelConfig(
        provider_env=("TEST_PROVIDER",),
        model_env=("TEST_MODEL",),
    )
    assert config.resolve() == ("gemini", "gemini-2.0-flash")


def test_model_factory_creates_lazily_via_model_backed(monkeypatch):
    calls = []

    class RecordingFactory(ModelFactory):
        def create(self, **kwargs):  # noqa: D401 - test double
            calls.append(kwargs)
            return "fake-model"

    class Agent(ModelBacked):
        DEFAULT_MODEL_FACTORY = RecordingFactory()

        def __init__(self, model=None, model_factory=None):
            self._set_model(model, model_factory)

    agent = Agent()
    assert calls == []
    assert agent.model == "fake-model"
    assert calls == [{}]
    # Accessing the property again returns the cached model.
    assert agent.model == "fake-model"
    assert len(calls) == 1

    injected = Agent(model="injected-model")
    assert injected.model == "injected-model"
    assert len(calls) == 1


def test_model_backed_uses_injected_factory():
    class Agent(ModelBacked):
        def __init__(self, model=None, model_factory=None):
            self._set_model(model, model_factory)

    class StubFactory:
        def create(self):  # noqa: D401 - test double
            return "from-stub"

    agent = Agent(model_factory=StubFactory())
    assert agent.model == "from-stub"
