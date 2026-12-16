"""Model provider harness and role prompt engine for LangGraph agents."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, List, Optional
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import SystemMessage
from langchain_core.prompts import ChatPromptTemplate, SystemMessagePromptTemplate, MessagesPlaceholder
from langchain_openai import ChatOpenAI
from langchain_anthropic import ChatAnthropic

from config import config
from tools import get_coder_tools, get_reviewer_tools, get_all_tools

_ROLES_DIR = Path(__file__).resolve().parent / "roles"

_ROLE_FILE_MAP: Dict[str, str] = {
    "coder": "code-writer.md",
    "code_writer": "code-writer.md",
    "reviewer": "code-reviewer.md",
    "planner": "delegator.md",
    "task_delegator": "delegator.md",
    "task_chunker": "task_chunker.md",
    "orchestrator": "orchestrator.md",
    "product": "product.md",
    "groomer": "groomer.md",
    "memory": "memory-curator.md",
}


def load_role_prompt(role_name: str) -> str:
    """Load role instruction prompt from the markdown file in roles/."""
    file_name = _ROLE_FILE_MAP.get(role_name.lower())
    if not file_name:
        raise ValueError(
            f"Unknown role '{role_name}'. Available roles: {list(_ROLE_FILE_MAP.keys())}"
        )
    prompt_file = _ROLES_DIR / file_name
    if not prompt_file.exists():
        raise FileNotFoundError(f"Role prompt file not found: {prompt_file}")
    
    with open(prompt_file, "r", encoding="utf-8") as f:
        return f.read().strip()


def _resolve_default_max_tokens(provider_clean: str) -> int:
    """Return default max output tokens for tool calls, configurable via AGENTIC_MAX_TOKENS."""
    env_val = os.getenv("AGENTIC_MAX_TOKENS")
    if env_val:
        try:
            return int(env_val)
        except ValueError:
            pass
    # DeepSeek V3 (deepseek-chat) supports up to 8192 output tokens (default is 4096 if omitted).
    if provider_clean == "deepseek":
        return 8192
    # OpenAI, Anthropic, and Gemini models support 16384+ output tokens.
    return 16384


def create_model_instance(
    provider: str,
    model_name: str,
    temperature: float = 0.0,
    **kwargs,
) -> BaseChatModel:
    """Instantiate a chat model based on provider name."""
    provider_clean = provider.lower().strip()
    kwargs = dict(kwargs)
    if "max_tokens" not in kwargs:
        kwargs["max_tokens"] = _resolve_default_max_tokens(provider_clean)

    if provider_clean == "openai":
        api_key = config.openai_api_key or os.getenv("OPENAI_API_KEY", "sk-placeholder")
        return ChatOpenAI(
            model=model_name,
            api_key=api_key,
            temperature=temperature,
            **kwargs,
        )

    elif provider_clean == "deepseek":
        api_key = config.deepseek_api_key or os.getenv("DEEPSEEK_API_KEY", "sk-placeholder")
        base_url = config.deepseek_base_url or os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
        return ChatOpenAI(
            model=model_name,
            api_key=api_key,
            base_url=base_url,
            temperature=temperature,
            **kwargs,
        )

    elif provider_clean == "anthropic":
        api_key = config.anthropic_api_key or os.getenv("ANTHROPIC_API_KEY", "sk-ant-placeholder")
        return ChatAnthropic(
            model=model_name,
            api_key=api_key,
            temperature=temperature,
            **kwargs,
        )

    elif provider_clean == "gemini":
        # Support Gemini through OpenAI-compatible endpoint or standard key
        api_key = config.gemini_api_key or os.getenv("GEMINI_API_KEY", "placeholder")
        return ChatOpenAI(
            model=model_name,
            api_key=api_key,
            base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
            temperature=temperature,
            **kwargs,
        )

    else:
        raise ValueError(f"Unsupported model provider: '{provider}'")


def get_model_for_role(role_name: str, temperature: float = 0.0) -> BaseChatModel:
    """Lookup assigned model configuration and instantiate model for given role."""
    role_cfg = config.get_role_config(role_name)
    return create_model_instance(
        provider=role_cfg.provider,
        model_name=role_cfg.model,
        temperature=temperature,
    )


def get_role_prompt_template(role_name: str) -> ChatPromptTemplate:
    """Create a LangChain ChatPromptTemplate with the role system message."""
    sys_prompt = load_role_prompt(role_name)
    return ChatPromptTemplate.from_messages([
        SystemMessage(content=sys_prompt),
        MessagesPlaceholder(variable_name="messages", optional=True),
    ])


def get_agent_with_tools(role_name: str, tools: Optional[List] = None):
    """Return model with bound tools according to role."""
    model = get_model_for_role(role_name)
    if tools is None:
        role_lower = role_name.lower()
        if role_lower in ("coder", "code_writer"):
            tools = get_coder_tools()
        elif role_lower == "reviewer":
            tools = get_reviewer_tools()
        else:
            tools = []

    if tools:
        return model.bind_tools(tools)
    return model
