"""Master agent: human-facing, stateful LangGraph conversation.

The master agent is the single human-facing control plane described in
``docs/SPEC.md`` and ``src/roles/master.agents.md``. Downstream pipelines and
tools are not implemented yet, so this module provides a minimal graph that:

* holds a back-and-forth conversation with the user across turns
* persists conversation state through a LangGraph checkpointer
* optionally calls tools when tools are registered on the agent

The graph is deliberately tool-agnostic: tools can be injected into
:class:`MasterAgent` as they become available, and calls to unregistered tools
receive an explicit error message instead of crashing the conversation.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Any, List, Optional, Sequence

from dotenv import load_dotenv
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.tools import BaseTool
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, MessagesState, StateGraph

ROLE_FILE = Path(__file__).resolve().parent / "roles" / "master.agents.md"
DEFAULT_THREAD_ID = "master"
DEFAULT_RECURSION_LIMIT = 25

DEFAULT_SYSTEM_PROMPT = (
    "You are the master agent, the human-facing control plane for the "
    "software factory. Keep answers concise, keep active context minimal, "
    "and delegate work to downstream agents whenever possible."
)


class MasterState(MessagesState):
    """Conversation state for the master agent.

    ``MessagesState`` supplies a ``messages`` field merged with ``add_messages``
    so each graph invocation appends new turns to the conversation history.
    """


def load_role_prompt() -> str:
    """Load the master agent role prompt, falling back to a short default."""
    try:
        return ROLE_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return DEFAULT_SYSTEM_PROMPT


def default_tools() -> List[BaseTool]:
    """Return the tools currently available to the master agent.

    Downstream agents and tools from ``src/roles/master.agents.md`` are not
    implemented yet. Register tools here or pass them to :class:`MasterAgent`
    when they become available.
    """
    return []


def _default_model_name(provider: str) -> str:
    return {
        "openai": "gpt-4o",
        "deepseek": "deepseek-chat",
        "anthropic": "claude-3-5-sonnet-latest",
        "gemini": "gemini-2.0-flash",
    }.get(provider, "gpt-4o")


def create_chat_model(
    *,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    temperature: float = 0.0,
) -> Any:
    """Create the chat model for the master agent from environment settings.

    Provider/model resolution order:
    1. Explicit function arguments
    2. ``MASTER_AGENT_PROVIDER`` / ``MASTER_AGENT_MODEL``
    3. ``ROLE_ORCHESTRATOR_PROVIDER`` / ``ROLE_ORCHESTRATOR_MODEL``
    4. ``openai`` / provider default model
    """
    load_dotenv()

    resolved_provider = (
        provider
        or os.getenv("MASTER_AGENT_PROVIDER")
        or os.getenv("ROLE_ORCHESTRATOR_PROVIDER")
        or "openai"
    ).strip().lower()
    resolved_model = (
        model
        or os.getenv("MASTER_AGENT_MODEL")
        or os.getenv("ROLE_ORCHESTRATOR_MODEL")
        or _default_model_name(resolved_provider)
    ).strip()

    if resolved_provider in {"openai", "deepseek", "gemini"}:
        from langchain_openai import ChatOpenAI

        if resolved_provider == "openai":
            return ChatOpenAI(
                model=resolved_model,
                api_key=os.getenv("OPENAI_API_KEY", "sk-placeholder"),
                temperature=temperature,
            )
        if resolved_provider == "deepseek":
            return ChatOpenAI(
                model=resolved_model,
                api_key=os.getenv("DEEPSEEK_API_KEY", "sk-placeholder"),
                base_url=os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com"),
                temperature=temperature,
            )
        return ChatOpenAI(
            model=resolved_model,
            api_key=os.getenv("GEMINI_API_KEY", "placeholder"),
            base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
            temperature=temperature,
        )

    if resolved_provider == "anthropic":
        from langchain_anthropic import ChatAnthropic

        return ChatAnthropic(
            model=resolved_model,
            api_key=os.getenv("ANTHROPIC_API_KEY", "sk-ant-placeholder"),
            temperature=temperature,
        )

    raise ValueError(f"Unsupported master agent provider: {resolved_provider!r}")


def message_text(message: BaseMessage) -> str:
    """Extract plain text from a message whose content may be multimodal blocks."""
    content = message.content
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text", "")))
        return "".join(parts)
    return str(content)


class MasterAgent:
    """Stateful LangGraph conversation wrapper for the master agent."""

    def __init__(
        self,
        *,
        model: Optional[Any] = None,
        tools: Optional[Sequence[BaseTool]] = None,
        system_prompt: Optional[str] = None,
        checkpointer: Optional[Any] = None,
        thread_id: str = DEFAULT_THREAD_ID,
        recursion_limit: int = DEFAULT_RECURSION_LIMIT,
    ) -> None:
        self._model = model
        self._tools: List[BaseTool] = list(tools) if tools is not None else default_tools()
        self._tool_map = {tool.name: tool for tool in self._tools}
        self._system_prompt = system_prompt or load_role_prompt()
        self._checkpointer = checkpointer or MemorySaver()
        self._thread_id = thread_id
        self._recursion_limit = recursion_limit
        self._app: Optional[Any] = None
        self._lock = threading.Lock()

    # -- graph construction ----------------------------------------------

    def _agent_node(self, state: MasterState) -> dict:
        history = list(state.get("messages", []))
        messages: List[BaseMessage] = []
        if not history or not isinstance(history[0], SystemMessage):
            messages.append(SystemMessage(content=self._system_prompt))
        messages.extend(history)

        model = self._resolved_model
        response = model.invoke(messages)
        return {"messages": [response]}

    def _tool_node(self, state: MasterState) -> dict:
        last = state["messages"][-1]
        tool_calls = list(getattr(last, "tool_calls", None) or [])
        results: List[ToolMessage] = []

        for call in tool_calls:
            name = call.get("name", "")
            args = call.get("args") or {}
            call_id = call.get("id") or name
            tool = self._tool_map.get(name)

            if tool is None:
                results.append(
                    ToolMessage(
                        content=(
                            f"Tool '{name}' is not available yet. "
                            "Downstream tools for the master agent have not been implemented."
                        ),
                        tool_call_id=call_id,
                        name=name,
                    )
                )
                continue

            try:
                result = tool.invoke(args)
            except Exception as exc:  # noqa: BLE001 - surface tool errors to the model
                result = f"Tool '{name}' failed: {exc}"

            results.append(
                ToolMessage(content=str(result), tool_call_id=call_id, name=name)
            )

        return {"messages": results}

    @staticmethod
    def _route_after_agent(state: MasterState) -> str:
        last = state["messages"][-1]
        tool_calls = getattr(last, "tool_calls", None) or []
        return "tools" if tool_calls else END

    def _build_graph(self, model: Any) -> Any:
        self._resolved_model = model

        builder = StateGraph(MasterState)
        builder.add_node("agent", self._agent_node)
        builder.add_node("tools", self._tool_node)
        builder.add_edge(START, "agent")
        builder.add_conditional_edges(
            "agent",
            self._route_after_agent,
            {"tools": "tools", END: END},
        )
        builder.add_edge("tools", "agent")
        return builder.compile(checkpointer=self._checkpointer)

    def _ensure_app(self) -> Any:
        if self._app is not None:
            return self._app
        with self._lock:
            if self._app is None:
                model = self._model or create_chat_model()
                if self._tools:
                    model = model.bind_tools(self._tools)
                self._app = self._build_graph(model)
            return self._app

    # -- public conversation API -----------------------------------------

    @property
    def app(self) -> Any:
        """The compiled LangGraph application (built lazily)."""
        return self._ensure_app()

    def send(self, prompt: str, *, thread_id: Optional[str] = None) -> str:
        """Send a user prompt and return the master agent's latest text reply."""
        app = self._ensure_app()
        config = {
            "configurable": {"thread_id": thread_id or self._thread_id},
            "recursion_limit": self._recursion_limit,
        }
        result = app.invoke(
            {"messages": [HumanMessage(content=prompt)]},
            config=config,
        )
        return self._extract_reply(result.get("messages", []))

    def chat(self, prompt: str) -> str:
        """CLI-compatible alias for :meth:`send`."""
        return self.send(prompt)

    def reset(self, *, thread_id: Optional[str] = None) -> None:
        """Drop stored history for the given thread so the next turn starts fresh."""
        target = thread_id or self._thread_id
        delete = getattr(self._checkpointer, "delete_thread", None)
        if callable(delete):
            delete(target)
            return
        storage = getattr(self._checkpointer, "storage", None)
        if isinstance(storage, dict):
            storage.pop(target, None)

    @staticmethod
    def _extract_reply(messages: Sequence[BaseMessage]) -> str:
        for message in reversed(list(messages)):
            if isinstance(message, AIMessage):
                return message_text(message)
        return ""
