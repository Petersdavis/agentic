"""Shared tool-calling loop primitives for tool-using agents.

``MasterAgent`` runs a stateful LangGraph wrapper around this logic; one-shot
roles invoked through ``exec_agent`` use :func:`run_tool_loop`. Both share
:func:`execute_tool_calls` so unknown-tool handling and error conversion stay
identical across agents.

Telemetry: when an invocation is active (see
``docs/decisions/0009-telemetry-invocation-contract.md``), each tool call is
recorded with its round, call order, duration, status, bounded error type, and
result size, and each round opens a ``tool.call`` span. The ``on_tool_call``
callback stays available for callers that inspect tool results, for example to
capture a merge commit sha.
"""

from __future__ import annotations

import contextlib
import time
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence

from langchain_core.messages import BaseMessage, ToolMessage
from langchain_core.tools import BaseTool

from logger.invocation import (
    classify_error,
    current_agent,
    current_role,
    current_telemetry,
)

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


@contextlib.contextmanager
def _tool_span(
    telemetry: Optional[Any],
    *,
    name: str,
    round_index: Optional[int],
    call_index: int,
    sequence: int,
    failed: bool = False,
    error: Optional[str] = None,
) -> Iterator[Any]:
    """Open a ``tool.call`` span and record duration and outcome on it."""
    if telemetry is None:
        yield None
        return
    attributes: Dict[str, Any] = {
        "tool.name": str(name or "unknown"),
        "tool.call_index": call_index,
        "tool.sequence": sequence,
    }
    if round_index is not None:
        attributes["tool.round_index"] = round_index
    started = time.perf_counter()
    status = "error" if failed else "ok"
    span_error = error
    with telemetry.span(
        "tool.call", agent=current_agent() or "unknown", attributes=attributes
    ) as span:
        try:
            yield span
        except Exception as exc:  # noqa: BLE001 - re-raised to the tool loop
            status = "error"
            span_error = str(exc)
            raise
        finally:
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            telemetry.set_span_attributes(
                span,
                {
                    "tool.status": status,
                    "tool.duration_ms": round(elapsed_ms, 2),
                    "tool.error_type": classify_error(span_error) if span_error else None,
                },
            )


def execute_tool_calls(
    tool_map: Mapping[str, BaseTool],
    tool_calls: Sequence[dict],
    *,
    on_tool_call: Optional[ToolCallLogger] = None,
    round_index: Optional[int] = None,
    sequence_start: int = 0,
    telemetry: Optional[Any] = None,
) -> List[ToolMessage]:
    """Execute ``tool_calls`` and return one ``ToolMessage`` per call."""
    results: List[ToolMessage] = []
    resolved_telemetry = telemetry or current_telemetry()
    for call_index, call in enumerate(tool_calls):
        name = call.get("name", "")
        args = call.get("args") or {}
        call_id = call.get("id") or name
        tool = tool_map.get(name)
        sequence = sequence_start + call_index

        started = time.perf_counter()
        status = "ok"
        error: Optional[str] = None
        error_type: Optional[str] = None
        if tool is None:
            content = (
                f"Tool '{name}' is not available yet. "
                f"Available tools: {', '.join(sorted(tool_map)) or '(none)'}."
            )
            status = "error"
            error = content
            error_type = "unknown_tool"
            with _tool_span(
                resolved_telemetry,
                name=name,
                round_index=round_index,
                call_index=call_index,
                sequence=sequence,
                failed=True,
                error=error,
            ):
                pass
        else:
            try:
                with _tool_span(
                    resolved_telemetry,
                    name=name,
                    round_index=round_index,
                    call_index=call_index,
                    sequence=sequence,
                ):
                    content = str(tool.invoke(args))
            except Exception as exc:  # noqa: BLE001 - surface tool errors to the model
                content = f"Tool '{name}' failed: {exc}"
                status = "error"
                error = str(exc)
                error_type = "tool_error"
        duration_ms = (time.perf_counter() - started) * 1000.0

        if on_tool_call is not None:
            on_tool_call(name, args, content)
        if resolved_telemetry is not None:
            resolved_telemetry.record_tool_call(
                agent=current_agent() or "unknown",
                tool=name,
                args=args,
                result=content,
                duration_ms=duration_ms,
                status=status,
                error=error,
                error_type=error_type,
                role=current_role(),
                round_index=round_index,
                call_index=call_index,
                sequence=sequence,
            )
        results.append(ToolMessage(content=content, tool_call_id=call_id, name=name))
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
    telemetry = current_telemetry()
    sequence = 0

    for round_index in range(rounds):
        response = model.invoke(conversation)
        tool_calls = list(getattr(response, "tool_calls", None) or [])
        if not tool_calls:
            return response
        conversation.append(response)
        conversation.extend(
            execute_tool_calls(
                tool_map,
                tool_calls,
                on_tool_call=on_tool_call,
                round_index=round_index,
                sequence_start=sequence,
                telemetry=telemetry,
            )
        )
        sequence += len(tool_calls)

    if telemetry is not None:
        telemetry.record_budget_exceeded(
            agent=current_agent() or "unknown",
            role=current_role(),
        )
    raise ToolLoopBudgetExceeded(
        f"tool loop exceeded {rounds} round(s) without a final reply"
    )


__all__ = [
    "DEFAULT_MAX_TOOL_ROUNDS",
    "ToolCallLogger",
    "ToolLoopBudgetExceeded",
    "bind_tools",
    "execute_tool_calls",
    "run_tool_loop",
]
