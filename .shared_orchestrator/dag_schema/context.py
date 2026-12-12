"""Extra-context injection for DAG nodes.

A node may declare a list of :class:`~dag_schema.types.ContextInjection`
entries.  Each entry names exactly one *source*:

``file``
    A path (relative to the repo root) whose contents are inlined, e.g.
    ``soul.md``, ``skills.md`` or a role prompt such as
    ``.shared_orchestrator/roles/code-writer.md``.
``text``
    A free-form literal context block.
``state_key``
    A key read from the runtime state dict.
``blob``
    A named runtime payload resolved from the ``context_blobs`` mapping passed
    to :func:`resolve_context`.  This is the generic escape hatch that lets a
    caller hand *any* extra file or blob (``soul.md``, ``skills.md``, a task
    spec, a diff, ...) to a generic node without editing the pipeline YAML.

Every entry also carries a ``role`` label (``system_prompt``, ``instructions``,
``skill``, ``memory``, ``feedback``, ``context``, ...) so prompt builders can
group payloads, and an ``optional`` flag: a missing file, absent state key or
unknown blob is an error unless ``optional: true``.

This module is deliberately *pure*: it never touches the filesystem beyond
reading the requested files and never mutates the state mapping.  The result is
a :class:`NodeContext` that the execution contract hands to a node handler.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from .types import ContextInjection

PathLike = Union[str, Path]

#: Role label used when a context entry does not declare one.
DEFAULT_CONTEXT_ROLE = "context"

#: Role labels that are rendered as system-level instructions.
SYSTEM_ROLES: Tuple[str, ...] = ("system_prompt", "instructions", "skill", "soul")

#: Role labels that are rendered as user-level context.
USER_ROLES: Tuple[str, ...] = ("context", "memory", "feedback", "diff", "validation")


class ContextResolutionError(ValueError):
    """Raised when a required context payload cannot be resolved."""


@dataclass(frozen=True)
class ResolvedContext:
    """A single resolved context payload."""

    role: str
    source: str  # "file" | "text" | "state_key" | "blob"
    value: str
    label: Optional[str] = None
    origin: Optional[str] = None  # file path, state key or blob name

    def to_dict(self) -> Dict[str, Any]:
        return {
            "role": self.role,
            "source": self.source,
            "value": self.value,
            "label": self.label,
            "origin": self.origin,
        }


@dataclass(frozen=True)
class NodeContext:
    """The fully resolved extra-context bundle for one node invocation."""

    entries: Tuple[ResolvedContext, ...] = ()

    def by_role(self, role: str) -> Tuple[ResolvedContext, ...]:
        """Return every entry whose ``role`` equals ``role``."""
        return tuple(e for e in self.entries if e.role == role)

    def roles(self) -> Tuple[str, ...]:
        """Return the distinct roles present, in first-seen order."""
        seen: List[str] = []
        for entry in self.entries:
            if entry.role not in seen:
                seen.append(entry.role)
        return tuple(seen)

    def get(self, label: str) -> Optional[ResolvedContext]:
        """Return the first entry whose ``label`` equals ``label``."""
        for entry in self.entries:
            if entry.label == label:
                return entry
        return None

    def system_blocks(self) -> Tuple[str, ...]:
        """Return the values of every system-level entry, in order."""
        return tuple(e.value for e in self.entries if e.role in SYSTEM_ROLES)

    def user_blocks(self) -> Tuple[str, ...]:
        """Return the values of every user-level entry, in order."""
        return tuple(e.value for e in self.entries if e.role in USER_ROLES)

    def render(self) -> str:
        """Render the whole bundle as a labelled prompt block.

        Each entry becomes a ``## <role>[: <label>]`` section followed by its
        value.  Empty bundles render to an empty string.
        """
        if not self.entries:
            return ""
        sections: List[str] = []
        for entry in self.entries:
            heading = entry.role
            if entry.label:
                heading = f"{heading}: {entry.label}"
            sections.append(f"## {heading}\n{entry.value}")
        return "\n\n".join(sections)

    def is_empty(self) -> bool:
        return not self.entries

    def to_dict(self) -> Dict[str, Any]:
        return {"entries": [e.to_dict() for e in self.entries]}


def _resolve_file(
    injection: ContextInjection,
    repo_root: Optional[PathLike],
) -> ResolvedContext:
    raw_path = str(injection.file or "").strip()
    if not raw_path:
        raise ContextResolutionError("context entry has an empty 'file' path")
    path = Path(raw_path)
    if not path.is_absolute():
        base = Path(repo_root) if repo_root is not None else Path.cwd()
        path = base / path
    try:
        value = path.read_text(encoding="utf-8")
    except OSError as exc:
        if injection.optional:
            return ResolvedContext(
                role=injection.role or DEFAULT_CONTEXT_ROLE,
                source="file",
                value="",
                label=injection.label,
                origin=raw_path,
            )
        raise ContextResolutionError(
            f"cannot read context file {raw_path!r}: {exc}"
        ) from exc
    return ResolvedContext(
        role=injection.role or DEFAULT_CONTEXT_ROLE,
        source="file",
        value=value,
        label=injection.label,
        origin=raw_path,
    )


def _resolve_text(injection: ContextInjection) -> ResolvedContext:
    return ResolvedContext(
        role=injection.role or DEFAULT_CONTEXT_ROLE,
        source="text",
        value=str(injection.text or ""),
        label=injection.label,
        origin=None,
    )


def _resolve_state_key(
    injection: ContextInjection,
    state: Optional[Mapping[str, Any]],
) -> ResolvedContext:
    key = str(injection.state_key or "").strip()
    if not key:
        raise ContextResolutionError("context entry has an empty 'state_key'")
    mapping = state or {}
    if key not in mapping or mapping[key] is None:
        if injection.optional:
            return ResolvedContext(
                role=injection.role or DEFAULT_CONTEXT_ROLE,
                source="state_key",
                value="",
                label=injection.label,
                origin=key,
            )
        raise ContextResolutionError(
            f"required context state key {key!r} is missing or empty"
        )
    raw_value = mapping[key]
    if isinstance(raw_value, str):
        value = raw_value
    elif isinstance(raw_value, (list, tuple)):
        value = "\n".join(str(item) for item in raw_value)
    else:
        value = str(raw_value)
    return ResolvedContext(
        role=injection.role or DEFAULT_CONTEXT_ROLE,
        source="state_key",
        value=value,
        label=injection.label,
        origin=key,
    )


def _stringify_blob(raw_value: Any) -> str:
    """Render an arbitrary blob payload as prompt text."""
    if isinstance(raw_value, str):
        return raw_value
    if isinstance(raw_value, (list, tuple)):
        return "\n".join(str(item) for item in raw_value)
    if isinstance(raw_value, Mapping):
        import json

        try:
            return json.dumps(dict(raw_value), indent=2, default=str)
        except (TypeError, ValueError):  # pragma: no cover - defensive
            return str(raw_value)
    return str(raw_value)


def _resolve_blob(
    injection: ContextInjection,
    blobs: Optional[Mapping[str, Any]],
) -> ResolvedContext:
    name = str(injection.blob or "").strip()
    if not name:
        raise ContextResolutionError("context entry has an empty 'blob' name")
    mapping = blobs or {}
    if name not in mapping or mapping[name] is None:
        if injection.optional:
            return ResolvedContext(
                role=injection.role or DEFAULT_CONTEXT_ROLE,
                source="blob",
                value="",
                label=injection.label,
                origin=name,
            )
        raise ContextResolutionError(
            f"required context blob {name!r} is not available "
            f"(available: {sorted(mapping) or 'none'})"
        )
    return ResolvedContext(
        role=injection.role or DEFAULT_CONTEXT_ROLE,
        source="blob",
        value=_stringify_blob(mapping[name]),
        label=injection.label,
        origin=name,
    )


def resolve_context(
    injections: Sequence[ContextInjection],
    state: Optional[Mapping[str, Any]] = None,
    *,
    repo_root: Optional[PathLike] = None,
    blobs: Optional[Mapping[str, Any]] = None,
) -> NodeContext:
    """Resolve ``injections`` against ``state``, ``blobs`` and the filesystem.

    ``blobs`` maps a blob name to an arbitrary payload (string, list or
    mapping) so a caller can inject extra files or blobs into a generic node
    without editing the pipeline YAML.

    Raises :class:`ContextResolutionError` when a non-optional payload cannot
    be resolved.  Optional payloads that are missing resolve to an empty value
    so prompt builders can skip them.
    """
    resolved: List[ResolvedContext] = []
    for injection in injections or ():
        if not isinstance(injection, ContextInjection):
            raise ContextResolutionError(
                f"expected a ContextInjection, got {type(injection).__name__}"
            )
        sources = [
            name
            for name, value in (
                ("file", injection.file),
                ("text", injection.text),
                ("state_key", injection.state_key),
                ("blob", injection.blob),
            )
            if value is not None
        ]
        if len(sources) != 1:
            raise ContextResolutionError(
                "context entry must set exactly one of 'file', 'text', "
                f"'state_key' or 'blob' (found: {sources or 'none'})"
            )
        source = sources[0]
        if source == "file":
            resolved.append(_resolve_file(injection, repo_root))
        elif source == "text":
            resolved.append(_resolve_text(injection))
        elif source == "state_key":
            resolved.append(_resolve_state_key(injection, state))
        else:
            resolved.append(_resolve_blob(injection, blobs))
    return NodeContext(entries=tuple(resolved))


def resolve_node_context(
    node: Any,
    state: Optional[Mapping[str, Any]] = None,
    *,
    repo_root: Optional[PathLike] = None,
    blobs: Optional[Mapping[str, Any]] = None,
) -> NodeContext:
    """Convenience wrapper resolving ``node.context`` for a :class:`Node`."""
    injections = getattr(node, "context", ()) or ()
    return resolve_context(injections, state, repo_root=repo_root, blobs=blobs)


__all__ = [
    "DEFAULT_CONTEXT_ROLE",
    "SYSTEM_ROLES",
    "USER_ROLES",
    "ContextResolutionError",
    "NodeContext",
    "ResolvedContext",
    "resolve_context",
    "resolve_node_context",
]
