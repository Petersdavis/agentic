"""Shared tool-calling loop primitives for tool-using agents.

``MasterAgent`` runs a stateful LangGraph wrapper around this logic; one-shot
roles invoked through ``exec_agent`` use :func:`run_tool_loop`. Both share
:func:`execute_tool_calls` so unknown-tool handling and error conversion stay
identical across agents.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from langchain_core.messages import BaseMessage, ToolMessage
from langchain_core.tools import BaseTool

ToolCallLogger = Callable[[str, Dict[str, Any], Any], None]

DEFAULT_MAX_TOOL_ROUNDS = 100


class ToolLoopBudgetExceeded(RuntimeError):
    """Raised when a tool loop exhausts its ``max_rounds`` budget.

    Callers that can make partial progress (the orchestrator) may treat this as
    a recoverable stop rather than an error.
    """


def bind_tools(model: Any, tools: Sequence[BaseTool]) -> Any:
    """Bind ``tools`` to ``model`` when it supports tool calling."""
    if not tools:
        return model
    bind = getattr(model, "bind_tools", None)
    if not callable(bind):
        return model
    try:
        return bind(tools)
    except NotImplementedError:
        return model


def execute_tool_calls(
    tool_map: Mapping[str, BaseTool],
    tool_calls: Sequence[dict],
    *,
    on_tool_call: Optional[ToolCallLogger] = None,
) -> List[ToolMessage]:
    """Execute ``tool_calls`` and return one ``ToolMessage`` per call."""
    results: List[ToolMessage] = []
    for call in tool_calls:
        name = call.get("name", "")
        args = call.get("args") or {}
        call_id = call.get("id") or name
        tool = tool_map.get(name)

        if tool is None:
            content = (
                f"Tool '{name}' is not available yet. "
                f"Available tools: {', '.join(sorted(tool_map)) or '(none)'}."
            )
        else:
            try:
                content = str(tool.invoke(args))
            except Exception as exc:  # noqa: BLE001 - surface tool errors to the model
                content = f"Tool '{name}' failed: {exc}"

        if on_tool_call is not None:
            on_tool_call(name, args, content)
        results.append(
            ToolMessage(content=content, tool_call_id=call_id, name=name)
        )
    return results


def run_tool_loop(
    model: Any,
    messages: Sequence[BaseMessage],
    *,
    tools: Sequence[BaseTool],
    max_rounds: int = DEFAULT_MAX_TOOL_ROUNDS,
    on_tool_call: Optional[ToolCallLogger] = None,
) -> BaseMessage:
    """Invoke ``model`` until it returns a reply without tool calls."""
    tool_map = {tool.name: tool for tool in tools}
    conversation: List[BaseMessage] = list(messages)
    rounds = max(1, int(max_rounds))

    for _ in range(rounds):
        response = model.invoke(conversation)
        tool_calls = list(getattr(response, "tool_calls", None) or [])
        if not tool_calls:
            return response
        conversation.append(response)
        conversation.extend(
            execute_tool_calls(tool_map, tool_calls, on_tool_call=on_tool_call)
        )

    raise ToolLoopBudgetExceeded(
        f"tool loop exceeded {rounds} round(s) without a final reply"
    )
