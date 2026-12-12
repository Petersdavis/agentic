"""Normalized in-memory model for the YAML DAG pipeline schema.

The dataclasses in this module are the canonical Python representation of a
pipeline definition.  They are intentionally *execution-only*: UI layout data
lives in :mod:`dag_schema.layout` and is never mixed into these objects.

Schema version history
----------------------
``1``
    Initial schema.  Graph metadata, entrypoint, nodes (generic verbs or
    custom nodes), edges, conditional transitions, terminal states, node
    arguments / context injection, retry / timeout metadata and an optional
    ``layout`` block that is stripped before execution.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

#: Current schema version understood by this package.
SCHEMA_VERSION = 1

#: Schema versions this package can load.
SUPPORTED_SCHEMA_VERSIONS: Tuple[int, ...] = (1,)

#: Reserved node id that represents a terminal state in the graph.
END = "__end__"

#: Reserved node id that represents the graph entrypoint marker.
START = "__start__"

#: Keys that are allowed at the top level of a pipeline document.
TOP_LEVEL_KEYS: Tuple[str, ...] = (
    "schema_version",
    "graph",
    "entrypoint",
    "nodes",
    "edges",
    "conditionals",
    "terminal_states",
    "layout",
)

#: Keys that are allowed inside the ``graph`` metadata block.
GRAPH_METADATA_KEYS: Tuple[str, ...] = (
    "id",
    "name",
    "description",
    "version",
    "owner",
    "tags",
    "state_schema",
    "checkpointer",
    "interactive",
    "metadata",
)

#: Keys that are allowed on a node definition.
NODE_KEYS: Tuple[str, ...] = (
    "id",
    "verb",
    "custom",
    "label",
    "description",
    "args",
    "context",
    "retry",
    "timeout",
    "terminal",
    "metadata",
)

#: Keys that are allowed on a retry policy.
RETRY_KEYS: Tuple[str, ...] = (
    "max_attempts",
    "backoff_seconds",
    "backoff_multiplier",
    "on_exhausted",
)

#: Keys that are allowed on a timeout policy.
TIMEOUT_KEYS: Tuple[str, ...] = (
    "seconds",
    "on_timeout",
)

#: Keys that are allowed on a context injection entry.
CONTEXT_KEYS: Tuple[str, ...] = (
    "file",
    "text",
    "state_key",
    "blob",
    "role",
    "optional",
    "label",
)

#: Context sources a single injection entry may declare (exactly one).
CONTEXT_SOURCES: Tuple[str, ...] = ("file", "text", "state_key", "blob")

#: Keys that are allowed on a conditional transition.
CONDITIONAL_KEYS: Tuple[str, ...] = (
    "from",
    "condition",
    "routes",
    "default",
)

#: Keys that are allowed on a plain edge.
EDGE_KEYS: Tuple[str, ...] = (
    "from",
    "to",
    "label",
)


@dataclass(frozen=True)
class RetryPolicy:
    """Retry metadata attached to a node.

    ``on_exhausted`` names the route taken when retries are exhausted; it is
    resolved against the node's outgoing transitions by the compiler.
    """

    max_attempts: int = 1
    backoff_seconds: float = 0.0
    backoff_multiplier: float = 1.0
    on_exhausted: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "max_attempts": self.max_attempts,
            "backoff_seconds": self.backoff_seconds,
            "backoff_multiplier": self.backoff_multiplier,
            "on_exhausted": self.on_exhausted,
        }


@dataclass(frozen=True)
class TimeoutPolicy:
    """Timeout metadata attached to a node."""

    seconds: float
    on_timeout: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {"seconds": self.seconds, "on_timeout": self.on_timeout}


@dataclass(frozen=True)
class ContextInjection:
    """A single extra-context payload injected into a node.

    Exactly one of ``file``, ``text``, ``state_key`` or ``blob`` must be
    provided:

    * ``file``      — path (relative to the repo root) of a file to inline,
      e.g. ``soul.md`` or ``skills.md``.
    * ``text``      — a free-form literal context block.
    * ``state_key`` — read the value from the runtime state dict.
    * ``blob``      — a named runtime payload (``soul``, ``skills``, ``task``,
      ``diff``, ...) resolved from the ``context_blobs`` service.  This is how
      a caller hands a generic node an arbitrary file or blob *without* editing
      the pipeline YAML.
    """

    file: Optional[str] = None
    text: Optional[str] = None
    state_key: Optional[str] = None
    blob: Optional[str] = None
    role: str = "context"
    optional: bool = False
    label: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "file": self.file,
            "text": self.text,
            "state_key": self.state_key,
            "blob": self.blob,
            "role": self.role,
            "optional": self.optional,
            "label": self.label,
        }


@dataclass(frozen=True)
class Node:
    """A single node in the pipeline.

    A node is either *generic* (``verb`` names a built-in verb from
    :mod:`dag_schema.verbs`) or *custom* (``custom`` names a registered
    callable).  Exactly one of the two must be set.
    """

    id: str
    verb: Optional[str] = None
    custom: Optional[str] = None
    label: Optional[str] = None
    description: Optional[str] = None
    args: Dict[str, Any] = field(default_factory=dict)
    context: Tuple[ContextInjection, ...] = ()
    retry: Optional[RetryPolicy] = None
    timeout: Optional[TimeoutPolicy] = None
    terminal: bool = False
    metadata: Dict[str, Any] = field(default_factory=dict)

    @property
    def is_custom(self) -> bool:
        return self.custom is not None

    @property
    def kind(self) -> str:
        """Return ``"custom"`` or ``"generic"`` for reporting purposes."""
        return "custom" if self.is_custom else "generic"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "verb": self.verb,
            "custom": self.custom,
            "label": self.label,
            "description": self.description,
            "args": dict(self.args),
            "context": [c.to_dict() for c in self.context],
            "retry": self.retry.to_dict() if self.retry else None,
            "timeout": self.timeout.to_dict() if self.timeout else None,
            "terminal": self.terminal,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class Edge:
    """An unconditional transition between two nodes."""

    source: str
    target: str
    label: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {"from": self.source, "to": self.target, "label": self.label}


@dataclass(frozen=True)
class ConditionalTransition:
    """A conditional transition out of ``source``.

    ``condition`` is either a named predicate reference (``"review_approved"``)
    or a small expression string (``"review_status == 'APPROVED'"``).  The
    representation is auto-detected by :mod:`dag_schema.conditions`.

    ``routes`` maps a route key to a target node id.  Route keys are the
    values a predicate may return (``"true"``/``"false"`` for expressions) or
    the literal ``END`` marker.
    """

    source: str
    condition: str
    routes: Dict[str, str] = field(default_factory=dict)
    default: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "from": self.source,
            "condition": self.condition,
            "routes": dict(self.routes),
            "default": self.default,
        }


@dataclass(frozen=True)
class GraphMetadata:
    """Execution metadata for the whole graph (never UI layout data)."""

    id: str
    name: Optional[str] = None
    description: Optional[str] = None
    version: Optional[str] = None
    owner: Optional[str] = None
    tags: Tuple[str, ...] = ()
    state_schema: str = "AgentState"
    checkpointer: str = "memory"
    interactive: bool = False
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "version": self.version,
            "owner": self.owner,
            "tags": list(self.tags),
            "state_schema": self.state_schema,
            "checkpointer": self.checkpointer,
            "interactive": self.interactive,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class Dag:
    """A fully normalized, execution-only pipeline definition."""

    schema_version: int
    graph: GraphMetadata
    entrypoint: str
    nodes: Tuple[Node, ...] = ()
    edges: Tuple[Edge, ...] = ()
    conditionals: Tuple[ConditionalTransition, ...] = ()
    terminal_states: Tuple[str, ...] = ()

    # -- lookups ---------------------------------------------------------
    def node(self, node_id: str) -> Node:
        """Return the node with ``node_id`` or raise :class:`KeyError`."""
        for node in self.nodes:
            if node.id == node_id:
                return node
        raise KeyError(f"Unknown node id: {node_id!r}")

    def node_ids(self) -> Tuple[str, ...]:
        return tuple(n.id for n in self.nodes)

    def outgoing(self, node_id: str) -> Tuple[Edge, ...]:
        return tuple(e for e in self.edges if e.source == node_id)

    def conditionals_from(self, node_id: str) -> Tuple[ConditionalTransition, ...]:
        return tuple(c for c in self.conditionals if c.source == node_id)

    def is_terminal(self, node_id: str) -> bool:
        return node_id == END or node_id in self.terminal_states

    def to_dict(self) -> Dict[str, Any]:
        """Serialize back to the canonical YAML-compatible mapping."""
        return {
            "schema_version": self.schema_version,
            "graph": self.graph.to_dict(),
            "entrypoint": self.entrypoint,
            "nodes": [n.to_dict() for n in self.nodes],
            "edges": [e.to_dict() for e in self.edges],
            "conditionals": [c.to_dict() for c in self.conditionals],
            "terminal_states": list(self.terminal_states),
        }


def normalize_target(target: Any) -> str:
    """Normalize a transition target to a canonical node id.

    Accepts ``None``/``"END"``/``"end"``/``"__end__"`` as the terminal marker.
    """
    if target is None:
        return END
    text = str(target).strip()
    if text.lower() in {"end", "__end__", "stop", "halt"}:
        return END
    return text


def normalize_route_key(key: Any) -> str:
    """Normalize a route key so ``True``/``"true"``/``"yes"`` compare equal."""
    if isinstance(key, bool):
        return "true" if key else "false"
    text = str(key).strip().lower()
    if text in {"yes", "y", "1"}:
        return "true"
    if text in {"no", "n", "0"}:
        return "false"
    return text


def as_list(value: Any) -> List[Any]:
    """Coerce a scalar/``None``/sequence into a list."""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]
