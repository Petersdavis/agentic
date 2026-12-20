"""Invocation identity, role normalization, and error classification.

Single source of truth for the telemetry invocation contract in
``docs/decisions/0009-telemetry-invocation-contract.md``:

* a closed ``ROLE_VALUES`` set and :func:`normalize_role` alias mapping;
* a bounded ``ERROR_TYPES`` set and :func:`classify_error` helper;
* :class:`InvocationContext`, a per-invocation counter bag tracked in a
  context variable so LLM requests and tool calls attribute to the innermost
  active invocation without threading arguments through every call site.
"""

from __future__ import annotations

import contextvars
import threading
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional

from logger.tokens import TokenUsage

ROLE_VALUES: tuple[str, ...] = (
    "master",
    "orchestrator",
    "task_manager",
    "task_expounder",
    "task_chunker",
    "task_groomer",
    "memory_manager",
    "worker",
    "reviewer",
    "merge",
    "file_summary",
    "other",
)

ERROR_TYPES: tuple[str, ...] = (
    "provider_error",
    "timeout",
    "rate_limit",
    "context_limit",
    "parse_error",
    "tool_error",
    "unknown_tool",
    "budget_exceeded",
    "database_error",
    "validation_error",
    "unknown",
)

_ROLE_ALIASES: dict[str, str] = {
    "master": "master",
    "orchestrator": "orchestrator",
    "task_manager": "task_manager",
    "task_expounder": "task_expounder",
    "expound": "task_expounder",
    "expounder": "task_expounder",
    "task_chunker": "task_chunker",
    "chunker": "task_chunker",
    "chunk": "task_chunker",
    "task_groomer": "task_groomer",
    "groomer": "task_groomer",
    "groom": "task_groomer",
    "memory_manager": "memory_manager",
    "worker": "worker",
    "worker_agent": "worker",
    "reviewer": "reviewer",
    "review": "reviewer",
    "review_agent": "reviewer",
    "merge": "merge",
    "merge_agent": "merge",
    "file_summary": "file_summary",
    "repo_ingestion": "file_summary",
}

# Ordered (needle, error_type) pairs; first match wins.
_ERROR_PATTERNS: tuple[tuple[str, str], ...] = (
    ("budget_exceeded", "budget_exceeded"),
    ("tool loop exceeded", "budget_exceeded"),
    ("max_rounds", "budget_exceeded"),
    ("rate limit", "rate_limit"),
    ("ratelimit", "rate_limit"),
    ("429", "rate_limit"),
    ("context length", "context_limit"),
    ("maximum context", "context_limit"),
    ("context_limit", "context_limit"),
    ("token limit", "context_limit"),
    ("timed out", "timeout"),
    ("timeout", "timeout"),
    ("unknown_tool", "unknown_tool"),
    ("unknown tool", "unknown_tool"),
    ("not available yet", "unknown_tool"),
    ("json", "parse_error"),
    ("parse", "parse_error"),
    ("decode", "parse_error"),
    ("integrity", "database_error"),
    ("sqlite", "database_error"),
    ("database", "database_error"),
    ("validation", "validation_error"),
    ("invalid", "validation_error"),
    ("tool_error", "tool_error"),
    ("tool '", "tool_error"),
    ("provider", "provider_error"),
    ("connection", "provider_error"),
    ("api ", "provider_error"),
)


def normalize_role(value: Any) -> str:
    """Map an agent, pipeline, or role name onto the closed role set."""
    if value is None:
        return "other"
    text = str(value).strip().lower()
    if text.endswith(".agents.md"):
        text = text[: -len(".agents.md")]
    text = text.replace("-", "_").replace(" ", "_")
    if not text:
        return "other"
    return _ROLE_ALIASES.get(text, "other")


def classify_error(value: Any) -> str:
    """Classify an exception or error message into a bounded error type."""
    if value is None:
        return "unknown"
    if isinstance(value, BaseException):
        text = f"{type(value).__name__} {value}".lower()
    else:
        text = str(value).lower()
    for needle, error_type in _ERROR_PATTERNS:
        if needle in text: 
            return error_type
    return "unknown"


def new_invocation_id() -> str:
    """Mint one invocation identifier."""
    return f"inv_{uuid.uuid4().hex}"


def current_run_id() -> Optional[str]:
    """Return the process run id when a run context is present."""
    try:
        from runtime.run_context import get_current_run_id

        return get_current_run_id()
    except Exception:  # noqa: BLE001 - telemetry must never fail callers
        return None


@dataclass
class InvocationContext:
    """Mutable telemetry state for one active role invocation."""

    invocation_id: str
    role: str
    agent: str
    pipeline: Optional[str] = None
    stage: Optional[str] = None
    project: Optional[str] = None
    entrypoint: Optional[str] = None
    model: Optional[str] = None
    parent_invocation_id: Optional[str] = None
    llm_requests: int = 0
    tool_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    total_tokens: int = 0
    #: Facade that owns this invocation; lets execution primitives attribute
    #: tool calls and rounds without importing the logger package.
    telemetry: Any = field(default=None, repr=False, compare=False)
    _lock: Any = field(default_factory=threading.Lock, repr=False, compare=False)

    def note_llm_request(self, usage: Optional[TokenUsage] = None) -> None:
        """Count one LLM request and accumulate its token usage."""
        with self._lock:
            self.llm_requests += 1
            if usage is None:
                return
            input_tokens = int(usage.input_tokens or 0)
            output_tokens = int(usage.output_tokens or 0)
            total_tokens = int(usage.total_tokens or 0)
            if not total_tokens and (input_tokens or output_tokens):
                total_tokens = input_tokens + output_tokens
            self.input_tokens += input_tokens
            self.output_tokens += output_tokens
            self.cached_tokens += int(usage.cached_tokens or 0)
            self.total_tokens += total_tokens

    def note_tool_call(self) -> None:
        """Count one executed tool call."""
        with self._lock:
            self.tool_calls += 1


_CURRENT_INVOCATION: contextvars.ContextVar[Optional[InvocationContext]] = (
    contextvars.ContextVar("agentic_invocation", default=None)
)


def current_invocation() -> Optional[InvocationContext]:
    """Return the innermost active invocation, or ``None``."""
    return _CURRENT_INVOCATION.get()


def current_invocation_id() -> Optional[str]:
    """Return the active invocation id, or ``None``."""
    context = current_invocation()
    return context.invocation_id if context is not None else None


def current_telemetry() -> Optional[Any]:
    """Return the telemetry facade owning the active invocation, or ``None``."""
    context = current_invocation()
    return context.telemetry if context is not None else None


def current_role() -> Optional[str]:
    """Return the active invocation role, or ``None``."""
    context = current_invocation()
    return context.role if context is not None else None


def current_agent() -> Optional[str]:
    """Return the active invocation agent label, or ``None``."""
    context = current_invocation()
    return context.agent if context is not None else None


def push_invocation(
    context: InvocationContext,
) -> contextvars.Token[Optional[InvocationContext]]:
    """Make ``context`` the innermost active invocation."""
    return _CURRENT_INVOCATION.set(context)


def pop_invocation(
    token: contextvars.Token[Optional[InvocationContext]],
) -> None:
    """Restore the previous invocation after :func:`push_invocation`."""
    _CURRENT_INVOCATION.reset(token)


__all__ = [
    "ERROR_TYPES",
    "InvocationContext",
    "ROLE_VALUES",
    "classify_error",
    "current_agent",
    "current_invocation",
    "current_invocation_id",
    "current_role",
    "current_run_id",
    "current_telemetry",
    "new_invocation_id",
    "normalize_role",
    "pop_invocation",
    "push_invocation",
]
