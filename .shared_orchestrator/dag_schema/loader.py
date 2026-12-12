"""YAML loader that turns a raw pipeline document into a normalized :class:`Dag`.

The loader is deliberately thin: it validates first (see
:mod:`dag_schema.validator`) and then performs a *total* normalization pass so
downstream consumers (compiler, UI serializer) never have to deal with
``None``/string-vs-list ambiguity.

Layout metadata is stripped here: the returned :class:`Dag` contains only
execution metadata.  Use :func:`dag_schema.layout.extract_layout` to read the
UI block from the same document.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Union

import yaml

from .conditions import PredicateRegistry, default_predicate_registry
from .types import (
    END,
    SCHEMA_VERSION,
    ConditionalTransition,
    ContextInjection,
    Dag,
    Edge,
    GraphMetadata,
    Node,
    RetryPolicy,
    TimeoutPolicy,
    as_list,
    normalize_route_key,
    normalize_target,
)
from .validator import DagValidationError, ValidationResult, validate_dag_document

PathLike = Union[str, Path]


class DagLoadError(ValueError):
    """Raised when a YAML document cannot be read or parsed."""


# ---------------------------------------------------------------------------
# Raw YAML reading
# ---------------------------------------------------------------------------
def read_yaml(path: PathLike) -> Any:
    """Read and parse a YAML file with ``yaml.safe_load``."""
    file_path = Path(path)
    try:
        text = file_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise DagLoadError(f"cannot read DAG file {file_path}: {exc}") from exc
    return parse_yaml(text, source=str(file_path))


def parse_yaml(text: str, source: str = "<string>") -> Any:
    """Parse a YAML string with ``yaml.safe_load``."""
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise DagLoadError(f"invalid YAML in {source}: {exc}") from exc


# ---------------------------------------------------------------------------
# Normalization helpers
# ---------------------------------------------------------------------------
def _normalize_context(raw: Any) -> tuple:
    entries: List[ContextInjection] = []
    for item in as_list(raw):
        if not isinstance(item, Mapping):
            continue
        entries.append(
            ContextInjection(
                file=item.get("file"),
                text=item.get("text"),
                state_key=item.get("state_key"),
                blob=item.get("blob"),
                role=str(item.get("role") or "context"),
                optional=bool(item.get("optional", False)),
                label=item.get("label"),
            )
        )
    return tuple(entries)


def _normalize_retry(raw: Any) -> Optional[RetryPolicy]:
    if not isinstance(raw, Mapping):
        return None
    return RetryPolicy(
        max_attempts=int(raw.get("max_attempts", 1)),
        backoff_seconds=float(raw.get("backoff_seconds", 0.0)),
        backoff_multiplier=float(raw.get("backoff_multiplier", 1.0)),
        on_exhausted=raw.get("on_exhausted"),
    )


def _normalize_timeout(raw: Any) -> Optional[TimeoutPolicy]:
    if not isinstance(raw, Mapping):
        return None
    return TimeoutPolicy(
        seconds=float(raw.get("seconds", 0.0)),
        on_timeout=raw.get("on_timeout"),
    )


def _normalize_node(raw: Mapping[str, Any]) -> Node:
    return Node(
        id=str(raw["id"]).strip(),
        verb=raw.get("verb"),
        custom=raw.get("custom"),
        label=raw.get("label"),
        description=raw.get("description"),
        args=dict(raw.get("args") or {}),
        context=_normalize_context(raw.get("context")),
        retry=_normalize_retry(raw.get("retry")),
        timeout=_normalize_timeout(raw.get("timeout")),
        terminal=bool(raw.get("terminal", False)),
        metadata=dict(raw.get("metadata") or {}),
    )


def _normalize_graph(raw: Mapping[str, Any]) -> GraphMetadata:
    return GraphMetadata(
        id=str(raw.get("id") or "pipeline").strip(),
        name=raw.get("name"),
        description=raw.get("description"),
        version=raw.get("version"),
        owner=raw.get("owner"),
        tags=tuple(str(t) for t in as_list(raw.get("tags"))),
        state_schema=str(raw.get("state_schema") or "AgentState"),
        checkpointer=str(raw.get("checkpointer") or "memory"),
        interactive=bool(raw.get("interactive", False)),
        metadata=dict(raw.get("metadata") or {}),
    )


def _normalize_edges(raw_edges: Any) -> tuple:
    edges: List[Edge] = []
    for raw in as_list(raw_edges):
        if not isinstance(raw, Mapping):
            continue
        edges.append(
            Edge(
                source=str(raw["from"]).strip(),
                target=normalize_target(raw.get("to")),
                label=raw.get("label"),
            )
        )
    return tuple(edges)


def _normalize_conditionals(raw_conditionals: Any) -> tuple:
    conditionals: List[ConditionalTransition] = []
    for raw in as_list(raw_conditionals):
        if not isinstance(raw, Mapping):
            continue
        routes: Dict[str, str] = {}
        for key, target in (raw.get("routes") or {}).items():
            routes[normalize_route_key(key)] = normalize_target(target)
        default = raw.get("default")
        conditionals.append(
            ConditionalTransition(
                source=str(raw["from"]).strip(),
                condition=str(raw["condition"]).strip(),
                routes=routes,
                default=normalize_target(default) if default is not None else None,
            )
        )
    return tuple(conditionals)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def build_dag(
    doc: Mapping[str, Any],
    *,
    registry: Optional[PredicateRegistry] = None,
    custom_nodes: Optional[Mapping[str, Any]] = None,
    allow_cycles: bool = False,
) -> Dag:
    """Validate ``doc`` and normalize it into a :class:`Dag`.

    Raises :class:`DagValidationError` when the document is invalid.
    """
    result = validate_dag_document(
        doc,
        registry=registry,
        custom_nodes=custom_nodes,
        allow_cycles=allow_cycles,
    )
    if not result.ok:
        raise DagValidationError(result)

    nodes = tuple(_normalize_node(raw) for raw in as_list(doc.get("nodes")))
    terminal_states = tuple(
        normalize_target(t) for t in as_list(doc.get("terminal_states"))
    )
    return Dag(
        schema_version=int(doc.get("schema_version", SCHEMA_VERSION)),
        graph=_normalize_graph(doc.get("graph") or {}),
        entrypoint=str(doc["entrypoint"]).strip(),
        nodes=nodes,
        edges=_normalize_edges(doc.get("edges")),
        conditionals=_normalize_conditionals(doc.get("conditionals")),
        terminal_states=terminal_states,
    )


def load_dag(
    path: PathLike,
    *,
    registry: Optional[PredicateRegistry] = None,
    custom_nodes: Optional[Mapping[str, Any]] = None,
    allow_cycles: bool = False,
) -> Dag:
    """Load a YAML DAG file into a normalized :class:`Dag`."""
    doc = read_yaml(path)
    if not isinstance(doc, Mapping):
        result = ValidationResult()
        result.add("$", "expected a mapping at the document root")
        raise DagValidationError(result)
    return build_dag(
        doc,
        registry=registry,
        custom_nodes=custom_nodes,
        allow_cycles=allow_cycles,
    )


def load_dag_with_layout(
    path: PathLike,
    *,
    registry: Optional[PredicateRegistry] = None,
    custom_nodes: Optional[Mapping[str, Any]] = None,
    allow_cycles: bool = False,
) -> tuple:
    """Load a YAML DAG file and return ``(dag, layout)``.

    ``layout`` is the raw UI metadata mapping (``{}`` when absent).  It is
    never merged into the returned :class:`Dag`.
    """
    from .layout import extract_layout

    doc = read_yaml(path)
    if not isinstance(doc, Mapping):
        result = ValidationResult()
        result.add("$", "expected a mapping at the document root")
        raise DagValidationError(result)
    dag = build_dag(
        doc,
        registry=registry,
        custom_nodes=custom_nodes,
        allow_cycles=allow_cycles,
    )
    return dag, extract_layout(doc)


def default_registry() -> PredicateRegistry:
    """Convenience re-export of the default predicate registry."""
    return default_predicate_registry()


__all__ = [
    "DagLoadError",
    "DagValidationError",
    "END",
    "build_dag",
    "default_registry",
    "load_dag",
    "load_dag_with_layout",
    "parse_yaml",
    "read_yaml",
]
