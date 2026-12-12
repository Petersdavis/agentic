"""Generic prompt assembly for verb handlers.

Before this module existed, every node built its own prompt in Python: the
worker had :func:`nodes.worker.build_worker_task_prompt`, the reviewer had an
inline ``eval_prompt`` f-string, the groomer had a bespoke backlog payload, and
so on.  That made each node a special case and forced a dedicated Python
function per use case.

This module replaces those bespoke builders with one reusable renderer:

* :func:`render_prompt` turns a :class:`~dag_schema.context.NodeContext` bundle
  plus a set of *state slices* into a single prompt string.  System-level
  payloads (``system_prompt``, ``instructions``, ``skill``, ``soul``) are
  rendered first, then the node's ``prompt_template``, then user-level payloads
  (``context``, ``memory``, ``feedback``, ``diff``, ``validation``, ...).
* :func:`render_state_slices` renders ``state_key`` payloads as labelled
  sections so a generic node can ingest arbitrary runtime data.
* :func:`render_task_brief` renders a task specification (id, title,
  requirements, context globs) as a compact brief.

Everything here is pure: no I/O, no LLM calls, no state mutation.  Handlers
(``llm_prompt``, ``workspace_edit``, ``review``) call these helpers so the
prompt shape is defined in exactly one place.
"""

from __future__ import annotations

from typing import Any, Iterable, List, Mapping, Optional, Sequence, Tuple

from .context import NodeContext

#: Role labels rendered as system-level instructions (mirrors ``context.SYSTEM_ROLES``).
SYSTEM_ROLE_ORDER: Tuple[str, ...] = ("system_prompt", "instructions", "skill", "soul")

#: Role labels rendered as user-level context, in rendering order.
USER_ROLE_ORDER: Tuple[str, ...] = (
    "context",
    "memory",
    "task",
    "diff",
    "validation",
    "feedback",
)


def _ordered_blocks(
    context: NodeContext,
    order: Sequence[str],
    *,
    include_unknown: bool,
) -> List[str]:
    """Return context values grouped by ``order``, optionally appending the rest."""
    blocks: List[str] = []
    seen: List[str] = []
    for role in order:
        for entry in context.by_role(role):
            if entry.value:
                blocks.append(entry.value)
        seen.append(role)
    if include_unknown:
        for entry in context.entries:
            if entry.role not in seen and entry.value:
                blocks.append(entry.value)
    return blocks


def render_state_slices(
    slices: Optional[Mapping[str, Any]],
    *,
    heading: str = "## {key}",
) -> str:
    """Render ``state_key`` payloads as labelled sections.

    ``slices`` maps a label to an arbitrary value (string, list or mapping).
    Empty/``None`` values are skipped.  Lists are rendered as bullet points and
    mappings as ``key: value`` lines so the output stays readable in a prompt.
    """
    if not slices:
        return ""
    sections: List[str] = []
    for key, value in slices.items():
        rendered = _render_value(value)
        if not rendered:
            continue
        sections.append(f"{heading.format(key=key)}\n{rendered}")
    return "\n\n".join(sections)


def _render_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (list, tuple)):
        items = [str(item).strip() for item in value if str(item).strip()]
        if not items:
            return ""
        return "\n".join(f"- {item}" for item in items)
    if isinstance(value, Mapping):
        lines = [f"{k}: {v}" for k, v in value.items() if v not in (None, "", [], {})]
        return "\n".join(lines)
    return str(value).strip()


def render_task_brief(task_spec: Optional[Mapping[str, Any]]) -> str:
    """Render a task specification as a compact brief.

    Returns an empty string when ``task_spec`` is empty so callers can skip the
    section entirely.
    """
    if not task_spec:
        return ""
    lines: List[str] = []
    task_id = task_spec.get("id") or task_spec.get("task_id")
    if task_id:
        lines.append(f"Task ID: {task_id}")
    title = task_spec.get("title")
    if title:
        lines.append(f"Title: {title}")
    requirements = task_spec.get("requirements") or []
    if requirements:
        lines.append("Requirements:")
        lines.extend(f"- {req}" for req in requirements)
    context_globs = task_spec.get("context") or []
    if context_globs:
        lines.append(f"Context globs: {list(context_globs)}")
    return "\n".join(lines)


def render_prompt(
    context: NodeContext,
    *,
    template: Optional[str] = None,
    state_slices: Optional[Mapping[str, Any]] = None,
    extra_blocks: Iterable[str] = (),
) -> str:
    """Render a complete prompt from a context bundle and state slices.

    Ordering:

    1. system-level context payloads (``system_prompt``, ``instructions``,
       ``skill``, ``soul``);
    2. the node's ``prompt_template`` (if any);
    3. rendered ``state_slices`` (labelled sections);
    4. user-level context payloads (``context``, ``memory``, ``task``,
       ``diff``, ``validation``, ``feedback``) plus any other roles;
    5. ``extra_blocks`` (free-form trailing text).

    Empty parts are dropped so the result never contains dangling separators.
    """
    parts: List[str] = []
    parts.extend(_ordered_blocks(context, SYSTEM_ROLE_ORDER, include_unknown=False))
    if template:
        parts.append(str(template))
    slices = render_state_slices(state_slices)
    if slices:
        parts.append(slices)
    parts.extend(_ordered_blocks(context, USER_ROLE_ORDER, include_unknown=True))
    parts.extend(str(block) for block in extra_blocks if block)
    return "\n\n".join(part for part in parts if part)


def render_system_prompt(context: NodeContext) -> str:
    """Return only the system-level blocks of ``context`` joined together."""
    return "\n\n".join(_ordered_blocks(context, SYSTEM_ROLE_ORDER, include_unknown=False))


__all__ = [
    "SYSTEM_ROLE_ORDER",
    "USER_ROLE_ORDER",
    "render_prompt",
    "render_state_slices",
    "render_system_prompt",
    "render_task_brief",
]
