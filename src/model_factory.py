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

DEFAULT_PROVIDER = "openai"

DEFAULT_PROVIDER_MODELS: dict[str, str] = {
    "openai": "gpt-4o",
    "deepseek": "deepseek-chat",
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

WORKER_AGENT_MODEL_CONFIG = ModelConfig(
    provider_env=("WORKER_AGENT_PROVIDER", "ROLE_CODER_PROVIDER"),
    model_env=("WORKER_AGENT_MODEL", "ROLE_CODER_MODEL"),
)

REVIEW_AGENT_MODEL_CONFIG = ModelConfig(
    provider_env=("REVIEW_AGENT_PROVIDER", "ROLE_REVIEWER_PROVIDER"),
    model_env=("REVIEW_AGENT_MODEL", "ROLE_REVIEWER_MODEL"),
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
