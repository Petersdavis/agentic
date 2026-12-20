"""Run a role prompt through the shared tool loop.

Layer-1 pipelines (``worker_agent``, ``review_agent``, ``merge_agent``) and the
orchestrator all share the same shape: resolve the role's tool set, bind it to
the chat model, and loop until the model stops requesting tools. This module is
the single place that wires those steps together.

Telemetry: the whole tool loop for one role execution is one invocation (see
``docs/decisions/0009-telemetry-invocation-contract.md``). When a telemetry
facade is passed or already active in context, the model is instrumented and
the invocation records duration, token totals, LLM request count, tool call
count, and terminal status.
"""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any, Iterator, Optional, Sequence

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.tools import BaseTool

from logger.invocation import current_telemetry, normalize_role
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
    telemetry: Optional[Any] = None,
    agent: Optional[str] = None,
    stream: Optional[str] = None,
    project: Optional[str] = None,
    entrypoint: Optional[str] = None,
    pipeline: Optional[str] = None,
    stage: Optional[str] = None,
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
    resolved_telemetry = telemetry or current_telemetry()
    if resolved_telemetry is not None:
        model = resolved_telemetry.wrap_model(
            model,
            agent=agent or role,
            stream=stream or entrypoint,
            project=project,
        )
    with _invocation(
        resolved_telemetry,
        role=role,
        agent=agent or role,
        stream=stream,
        project=project,
        entrypoint=entrypoint,
        pipeline=pipeline,
        stage=stage,
    ):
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


@contextlib.contextmanager
def _invocation(
    telemetry: Optional[Any],
    *,
    role: str,
    agent: str,
    stream: Optional[str],
    project: Optional[str],
    entrypoint: Optional[str],
    pipeline: Optional[str],
    stage: Optional[str],
) -> Iterator[None]:
    if telemetry is None:
        yield None
        return
    with telemetry.invocation(
        role=normalize_role(role),
        agent=agent,
        stream=stream,
        project=project,
        entrypoint=entrypoint,
        pipeline=pipeline,
        stage=stage,
    ):
        yield None
