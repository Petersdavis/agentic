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

import contextlib
import sys
import threading
from pathlib import Path
from typing import Any, Iterator, List, Optional, Sequence

_SRC_DIR = Path(__file__).resolve().parent
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from langchain_core.messages import (  # noqa: E402
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.tools import BaseTool  # noqa: E402
from langgraph.checkpoint.memory import MemorySaver  # noqa: E402
from langgraph.graph import END, START, MessagesState, StateGraph  # noqa: E402

from model_factory import (  # noqa: E402
    MASTER_MODEL_CONFIG,
    ModelFactory,
    default_model_name,
)
from tool_loop import execute_tool_calls  # noqa: E402

ROLE_FILE = Path(__file__).resolve().parent / "roles" / "master.agents.md"
DEFAULT_THREAD_ID = "master"
DEFAULT_RECURSION_LIMIT = 250

#: Prefix of the per-project conversation thread ids of ADR 0004
#: (``master:<project_id>``; ``master:default`` for the no-project bucket).
_CONVERSATION_THREAD_PREFIX = "master:"
_CONVERSATION_DEFAULT_BUCKET = "default"

DEFAULT_SYSTEM_PROMPT = (
    "You are the master agent, the human-facing control plane for the "
    "software factory. Keep answers concise, keep active context minimal, "
    "and delegate work to downstream agents whenever possible."
)


@contextlib.contextmanager
def _null_context() -> Iterator[None]:
    """No-op context manager used when telemetry is not injected."""
    yield None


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
    """Return the tools available to the master agent.

    The default set combines repository file tools with CLI tools that invoke
    the M1 pipelines and the generic role runner. Callers may still inject a
    custom ``tools`` sequence into :class:`MasterAgent`.
    """
    from tools.master_tools import build_master_tools

    return build_master_tools()


def _default_model_name(provider: str) -> str:
    """Backwards-compatible alias for the shared default model lookup."""
    return default_model_name(provider)


def _project_from_thread_id(thread_id: str) -> Optional[str]:
    """Best-effort project attribution for telemetry from a conversation thread.

    ADR 0004 names the per-project conversation threads ``master:<project_id>``,
    so the suffix is the project id. The historical bare ``master`` thread and
    the no-project bucket (``master:default``) carry no project.
    """
    if not thread_id.startswith(_CONVERSATION_THREAD_PREFIX):
        return None
    suffix = thread_id[len(_CONVERSATION_THREAD_PREFIX):].strip()
    if not suffix or suffix == _CONVERSATION_DEFAULT_BUCKET:
        return None
    return suffix


#: Factory configured with the master agent's environment fallbacks.
MASTER_MODEL_FACTORY = ModelFactory(MASTER_MODEL_CONFIG)


def create_chat_model(
    *,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    temperature: float = 0.0,
    factory: Optional[ModelFactory] = None,
) -> Any:
    """Create the chat model for the master agent from environment settings.

    Provider/model resolution order:
    1. Explicit function arguments
    2. ``MASTER_AGENT_PROVIDER`` / ``MASTER_AGENT_MODEL``
    3. ``ROLE_ORCHESTRATOR_PROVIDER`` / ``ROLE_ORCHESTRATOR_MODEL``
    4. ``openai`` / provider default model
    """
    resolved_factory = factory or MASTER_MODEL_FACTORY
    return resolved_factory.create(
        provider=provider,
        model=model,
        temperature=temperature,
    )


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
        model_factory: Optional[ModelFactory] = None,
        tools: Optional[Sequence[BaseTool]] = None,
        system_prompt: Optional[str] = None,
        checkpointer: Optional[Any] = None,
        thread_id: str = DEFAULT_THREAD_ID,
        recursion_limit: int = DEFAULT_RECURSION_LIMIT,
        telemetry: Optional[Any] = None,
    ) -> None:
        self._model = model
        self._model_factory = model_factory or MASTER_MODEL_FACTORY
        self._tools: List[BaseTool] = list(tools) if tools is not None else default_tools()
        self._tool_map = {tool.name: tool for tool in self._tools}
        self._system_prompt = system_prompt or load_role_prompt()
        self._checkpointer = checkpointer or MemorySaver()
        self._thread_id = thread_id
        self._recursion_limit = recursion_limit
        self._telemetry = telemetry
        self._app: Optional[Any] = None
        self._lock = threading.Lock()

    def _telemetry_fields(self) -> dict:
        fields: dict = {}
        resolved = getattr(self, "_resolved_model", None) or self._model
        model_name = getattr(resolved, "model_name", None) or getattr(
            resolved, "model", None
        )
        if isinstance(model_name, str) and model_name.strip():
            fields["model"] = model_name.strip()
        return fields

    # -- graph construction ----------------------------------------------

    def _agent_node(self, state: MasterState) -> dict:
        history = list(state.get("messages", []))
        messages: List[BaseMessage] = []
        if not history or not isinstance(history[0], SystemMessage):
            messages.append(SystemMessage(content=self._system_prompt))
        messages.extend(history)

        model = self._resolved_model
        span = (
            self._telemetry.span("master.turn", agent="master", stream="master")
            if self._telemetry is not None
            else _null_context()
        )
        with span:
            response = model.invoke(messages)
        return {"messages": [response]}

    def _tool_node(self, state: MasterState) -> dict:
        last = state["messages"][-1]
        tool_calls = list(getattr(last, "tool_calls", None) or [])
        results = execute_tool_calls(self._tool_map, tool_calls)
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
                model = self._model or create_chat_model(factory=self._model_factory)
                if self._tools:
                    model = model.bind_tools(self._tools)
                if self._telemetry is not None:
                    model = self._telemetry.wrap_model(
                        model, agent="master", stream="master", role="master"
                    )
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
        target_thread = thread_id or self._thread_id
        project = _project_from_thread_id(target_thread)
        config = {
            "configurable": {"thread_id": target_thread},
            "recursion_limit": self._recursion_limit,
        }
        fields = self._telemetry_fields()
        invocation = (
            self._telemetry.invocation(
                role="master",
                agent="master",
                stream="master",
                project=project,
                entrypoint="main",
                model=fields.get("model"),
            )
            if self._telemetry is not None
            else _null_context()
        )
        with invocation:
            if self._telemetry is not None:
                self._telemetry.log(
                    "agent_turn",
                    agent="master",
                    stream="master",
                    project=project,
                    thread_id=target_thread,
                    prompt=prompt[:1000],
                    **fields,
                )
            pending = self._unanswered_tool_messages(target_thread)
            result = app.invoke(
                {"messages": [*pending, HumanMessage(content=prompt)]},
                config=config,
            )
            reply = self._extract_reply(result.get("messages", []))
            if self._telemetry is not None:
                self._telemetry.log(
                    "agent_reply",
                    agent="master",
                    stream="master",
                    project=project,
                    thread_id=target_thread,
                    reply=reply[:1000],
                    **fields,
                )
        return reply

    def chat(self, prompt: str) -> str:
        """CLI-compatible alias for :meth:`send`."""
        return self.send(prompt)

    def _unanswered_tool_messages(self, thread_id: str) -> List[ToolMessage]:
        """Close tool calls left unanswered by an aborted graph turn.

        A turn that stops mid-loop (for example when the recursion limit is
        reached) leaves the checkpoint with an ``AIMessage`` whose ``tool_calls``
        have no matching ``ToolMessage``. Providers reject that history on the
        next request, so synthetic aborted results are appended to the input.
        """
        try:
            state = self._app.get_state(
                {"configurable": {"thread_id": thread_id}}
            )
        except Exception:  # noqa: BLE001 - recovery must never block a turn
            return []
        messages = list(
            (getattr(state, "values", None) or {}).get("messages") or []
        )
        pending: dict[str, str] = {}
        for message in messages:
            if isinstance(message, AIMessage):
                for call in getattr(message, "tool_calls", None) or []:
                    call_id = call.get("id") or call.get("name") or ""
                    if call_id:
                        pending[call_id] = call.get("name") or call_id
            elif isinstance(message, ToolMessage):
                pending.pop(getattr(message, "tool_call_id", None), None)
        return [
            ToolMessage(
                content="tool call aborted before completion",
                tool_call_id=call_id,
                name=name,
            )
            for call_id, name in pending.items()
        ]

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
