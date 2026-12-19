"""Run a role prompt through the shared tool loop.

Layer-1 pipelines (``worker_agent``, ``review_agent``, ``merge_agent``) and the
orchestrator all share the same shape: resolve the role's tool set, bind it to
the chat model, and loop until the model stops requesting tools. This module is
the single place that wires those steps together.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional, Sequence

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.tools import BaseTool

from pipelines.base import message_text
from tool_loop import DEFAULT_MAX_TOOL_ROUNDS, ToolCallLogger, bind_tools, run_tool_loop
from tools.role_tools import resolve_role_tools


def run_role_loop(
    model: Any,
    *,
    role: str,
    system_prompt: str,
    user_prompt: str,
    tools: Optional[Sequence[BaseTool]] = None,
    store: Optional[Any] = None,
    root: Optional[Path] = None,
    max_rounds: int = DEFAULT_MAX_TOOL_ROUNDS,
    on_tool_call: Optional[ToolCallLogger] = None,
) -> str:
    """Invoke ``model`` with a role prompt, its tools bound, and return the reply text.

    ``tools`` overrides tool resolution when supplied; otherwise the role's tool
    set is resolved from its ``agents.md`` contract. Roles without tools run as
    a single-shot completion.
    """
    resolved_tools = list(tools) if tools is not None else resolve_role_tools(
        role, store=store, root=root
    )
    messages = [
        SystemMessage(content=system_prompt),
        HumanMessage(content=user_prompt),
    ]
    if not resolved_tools:
        return message_text(model.invoke(messages))
    response = run_tool_loop(
        bind_tools(model, resolved_tools),
        messages,
        tools=resolved_tools,
        max_rounds=max_rounds,
        on_tool_call=on_tool_call,
    )
    return message_text(response)
