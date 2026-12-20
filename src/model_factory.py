"""Shared chat-model configuration and factory.

This module is the single source of truth for:

* provider default model names;
* provider/model environment-variable resolution;
* construction of the concrete LangChain chat model for each provider;
* the per-role/per-pipeline environment settings.

Agents and pipelines depend on :class:`ModelFactory` / :class:`ModelConfig`
instead of hard-coding model names or importing one another for model creation.
Keeping this module dependency-free (apart from ``dotenv`` and the provider
LangChain packages, which are imported lazily) avoids layering inversions.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Optional, Sequence

from dotenv import load_dotenv

DEFAULT_PROVIDER = "deepseek"

DEFAULT_PROVIDER_MODELS: dict[str, str] = {
    "openai": "gpt-4o",
    "deepseek": "deepseek-flash",
    "anthropic": "claude-3-5-sonnet-latest",
    "gemini": "gemini-2.0-flash",
}

#: Default environment fallbacks used by pipelines and role runners.
DEFAULT_PROVIDER_ENV: tuple[str, ...] = (
    "ROLE_PLANNER_PROVIDER",
    "ROLE_ORCHESTRATOR_PROVIDER",
)
DEFAULT_MODEL_ENV: tuple[str, ...] = (
    "ROLE_PLANNER_MODEL",
    "ROLE_ORCHESTRATOR_MODEL",
)


def default_model_name(provider: str) -> str:
    """Return the default model name for ``provider``."""
    return DEFAULT_PROVIDER_MODELS.get(provider, DEFAULT_PROVIDER_MODELS[DEFAULT_PROVIDER])


def resolve_setting(
    env_keys: Sequence[str], default: Optional[str] = None
) -> Optional[str]:
    """Return the first non-empty environment value for ``env_keys``."""
    for key in env_keys:
        value = os.getenv(key)
        if value is not None and value.strip():
            return value.strip()
    return default


def resolve_model_settings(
    provider: Optional[str] = None,
    model: Optional[str] = None,
    *,
    provider_env: Sequence[str] = DEFAULT_PROVIDER_ENV,
    model_env: Sequence[str] = DEFAULT_MODEL_ENV,
) -> tuple[str, Optional[str]]:
    """Resolve the provider and optional model name from args or environment.

    Explicit arguments win, then the provider/model environment fallbacks, and
    finally the default provider. ``model`` remains ``None`` when no model name
    was configured so callers can apply provider-specific defaults.
    """
    resolved_provider = (
        provider or resolve_setting(provider_env) or DEFAULT_PROVIDER
    ).strip().lower()
    resolved_model = (model or resolve_setting(model_env) or "").strip() or None
    return resolved_provider, resolved_model


@dataclass(frozen=True)
class ModelConfig:
    """Configuration describing how to resolve and build a chat model."""

    provider_env: tuple[str, ...] = DEFAULT_PROVIDER_ENV
    model_env: tuple[str, ...] = DEFAULT_MODEL_ENV
    provider: Optional[str] = None
    model: Optional[str] = None
    temperature: float = 0.0

    def resolve(
        self,
        *,
        provider: Optional[str] = None,
        model: Optional[str] = None,
    ) -> tuple[str, str]:
        """Resolve a concrete ``(provider, model_name)`` pair."""
        resolved_provider, resolved_model = resolve_model_settings(
            provider or self.provider,
            model or self.model,
            provider_env=self.provider_env,
            model_env=self.model_env,
        )
        return resolved_provider, resolved_model or default_model_name(resolved_provider)


class ModelFactory:
    """Builds provider-specific LangChain chat models from a :class:`ModelConfig`."""

    def __init__(self, config: Optional[ModelConfig] = None) -> None:
        self._config = config or ModelConfig()

    @property
    def config(self) -> ModelConfig:
        """The configuration used by this factory."""
        return self._config

    def resolve(
        self,
        *,
        provider: Optional[str] = None,
        model: Optional[str] = None,
    ) -> tuple[str, str]:
        """Resolve the provider and model name without constructing the model."""
        return self._config.resolve(provider=provider, model=model)

    def create(
        self,
        *,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        temperature: Optional[float] = None,
    ) -> Any:
        """Create a chat model for the resolved provider and model name."""
        load_dotenv()
        resolved_provider, resolved_model = self.resolve(provider=provider, model=model)
        resolved_temperature = (
            self._config.temperature if temperature is None else temperature
        )
        return self._build(
            resolved_provider,
            resolved_model,
            resolved_temperature,
        )

    @staticmethod
    def _build(provider: str, model: str, temperature: float) -> Any:
        if provider in {"openai", "deepseek", "gemini"}:
            from langchain_openai import ChatOpenAI

            if provider == "openai":
                return ChatOpenAI(
                    model=model,
                    api_key=os.getenv("OPENAI_API_KEY", "sk-placeholder"),
                    temperature=temperature,
                )
            if provider == "deepseek":
                return ChatOpenAI(
                    model=model,
                    api_key=os.getenv("DEEPSEEK_API_KEY", "sk-placeholder"),
                    base_url=os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com"),
                    temperature=temperature,
                )
            return ChatOpenAI(
                model=model,
                api_key=os.getenv("GEMINI_API_KEY", "placeholder"),
                base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
                temperature=temperature,
            )

        if provider == "anthropic":
            from langchain_anthropic import ChatAnthropic

            return ChatAnthropic(
                model=model,
                api_key=os.getenv("ANTHROPIC_API_KEY", "sk-ant-placeholder"),
                temperature=temperature,
            )

        raise ValueError(f"Unsupported model provider: {provider!r}")


# ----------------------------------------------------------------------
# Shared model configurations
# ----------------------------------------------------------------------

DEFAULT_MODEL_CONFIG = ModelConfig()

MASTER_MODEL_CONFIG = ModelConfig(
    provider_env=(
        "MASTER_AGENT_PROVIDER",
        "ROLE_ORCHESTRATOR_PROVIDER",
    ),
    model_env=(
        "MASTER_AGENT_MODEL",
        "ROLE_ORCHESTRATOR_MODEL",
    ),
)

TASK_GROOMER_MODEL_CONFIG = ModelConfig(
    provider_env=(
        "TASK_GROOMER_PROVIDER",
        "ROLE_PLANNER_PROVIDER",
        "ROLE_ORCHESTRATOR_PROVIDER",
    ),
    model_env=(
        "TASK_GROOMER_MODEL",
        "ROLE_PLANNER_MODEL",
        "ROLE_ORCHESTRATOR_MODEL",
    ),
)

REPO_INGESTION_MODEL_CONFIG = ModelConfig(
    provider_env=("REPO_INGESTION_PROVIDER", "MEMORY_MANAGER_PROVIDER"),
    model_env=("REPO_INGESTION_MODEL", "MEMORY_MANAGER_MODEL"),
)

MEMORY_MANAGER_MODEL_CONFIG = ModelConfig(
    provider_env=(
        "MEMORY_MANAGER_PROVIDER",
        "REPO_INGESTION_PROVIDER",
        "ROLE_PLANNER_PROVIDER",
        "ROLE_ORCHESTRATOR_PROVIDER",
    ),
    model_env=(
        "MEMORY_MANAGER_MODEL",
        "REPO_INGESTION_MODEL",
        "ROLE_PLANNER_MODEL",
        "ROLE_ORCHESTRATOR_MODEL",
    ),
)

WORKER_AGENT_MODEL_CONFIG = ModelConfig(
    provider_env=("WORKER_AGENT_PROVIDER", "ROLE_CODER_PROVIDER"),
    model_env=("WORKER_AGENT_MODEL", "ROLE_CODER_MODEL"),
)

REVIEW_AGENT_MODEL_CONFIG = ModelConfig(
    provider_env=("REVIEW_AGENT_PROVIDER", "ROLE_REVIEWER_PROVIDER"),
    model_env=("REVIEW_AGENT_MODEL", "ROLE_REVIEWER_MODEL"),
)

MERGE_AGENT_MODEL_CONFIG = ModelConfig(
    provider_env=("MERGE_AGENT_PROVIDER", "ROLE_MERGE_PROVIDER"),
    model_env=("MERGE_AGENT_MODEL", "ROLE_MERGE_MODEL"),
)

ORCHESTRATOR_AGENT_MODEL_CONFIG = ModelConfig(
    provider_env=(
        "ORCHESTRATOR_AGENT_PROVIDER",
        "ROLE_ORCHESTRATOR_PROVIDER",
    ),
    model_env=(
        "ORCHESTRATOR_AGENT_MODEL",
        "ROLE_ORCHESTRATOR_MODEL",
    ),
)

TASK_MANAGER_MODEL_CONFIG = ModelConfig(
    provider_env=(
        "ORCHESTRATOR_TASK_MANAGER_PROVIDER",
        "ROLE_TASK_MANAGER_PROVIDER",
        "ROLE_ORCHESTRATOR_PROVIDER",
    ),
    model_env=(
        "ORCHESTRATOR_TASK_MANAGER_MODEL",
        "ROLE_TASK_MANAGER_MODEL",
        "ROLE_ORCHESTRATOR_MODEL",
    ),
)

EXEC_AGENT_MODEL_CONFIG = ModelConfig(
    provider_env=(
        "ROLE_ORCHESTRATOR_PROVIDER",
        "ROLE_PLANNER_PROVIDER",
    ),
    model_env=(
        "ROLE_ORCHESTRATOR_MODEL",
        "ROLE_PLANNER_MODEL",
    ),
)


class ModelBacked:
    """Mixin providing a lazily-constructed ``model`` property.

    Subclasses set ``_model`` (an injected model instance or ``None``) and
    ``_model_factory`` (a :class:`ModelFactory`) during ``__init__``. The first
    access to :attr:`model` builds the model from the configured environment.

    Subclasses may override the class-level ``DEFAULT_MODEL_FACTORY`` to pick a
    default factory without repeating the lazy property boilerplate.

    An injected telemetry facade (see :meth:`_set_telemetry`) transparently
    wraps every resolved model so all LLM requests are captured with token
    usage.
    """

    DEFAULT_MODEL_FACTORY: ModelFactory = ModelFactory(DEFAULT_MODEL_CONFIG)

    _model: Optional[Any]
    _model_factory: Optional[ModelFactory]
    _telemetry: Optional[Any] = None
    _telemetry_agent: Optional[str] = None
    _telemetry_stream: str = "orchestrator"
    _telemetry_project: Optional[str] = None

    def _set_model(
        self,
        model: Optional[Any] = None,
        model_factory: Optional[ModelFactory] = None,
    ) -> None:
        """Initialise the model state; call from subclass ``__init__``."""
        self._model = model
        self._model_factory = model_factory

    def _set_telemetry(
        self,
        telemetry: Optional[Any] = None,
        *,
        agent: Optional[str] = None,
        stream: str = "orchestrator",
        project: Optional[str] = None,
        role: Optional[str] = None,
    ) -> None:
        """Inject a telemetry facade and bind the model wrapper agent label.

        ``role`` overrides the role derived from the agent label so a pipeline
        can attribute its model calls to a specific role (for example
        ``worker_agent`` -> ``worker``).
        """
        self._telemetry = telemetry
        self._telemetry_agent = agent
        self._telemetry_stream = stream
        self._telemetry_project = project
        self._telemetry_role = role

    def _resolve_model(
        self, attr: str, factory: Optional[ModelFactory] = None
    ) -> Any:
        """Return ``attr``, building it from ``factory`` on first access."""
        value = getattr(self, attr, None)
        if value is None:
            resolved_factory = (
                factory
                or getattr(self, "_model_factory", None)
                or self.DEFAULT_MODEL_FACTORY
            )
            value = resolved_factory.create()
            setattr(self, attr, value)
        return self._instrument_model(attr, value)

    def _instrument_model(self, attr: str, value: Any) -> Any:
        """Wrap ``value`` with the injected telemetry facade, caching the wrapper."""
        telemetry = getattr(self, "_telemetry", None)
        if telemetry is None or value is None:
            return value
        cache_attr = f"_instrumented_{attr}"
        cached = getattr(self, cache_attr, None)
        if cached is not None and getattr(cached, "_model", None) is value:
            return cached
        agent = getattr(self, "_telemetry_agent", None) or self.__class__.__name__
        wrapped = telemetry.wrap_model(
            value,
            agent=agent,
            stream=getattr(self, "_telemetry_stream", "orchestrator"),
            project=getattr(self, "_telemetry_project", None),
            role=getattr(self, "_telemetry_role", None),
        )
        setattr(self, cache_attr, wrapped)
        return wrapped

    @property
    def model(self) -> Any:
        """The chat model, constructed lazily from environment settings."""
        return self._resolve_model("_model")
