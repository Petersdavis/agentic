"""Structural validation for raw YAML DAG documents.

The validator works on the *raw* mapping produced by ``yaml.safe_load`` and
returns a list of :class:`ValidationIssue` objects.  It never raises for
user-facing schema problems; callers decide whether to raise
:class:`DagValidationError` (see :func:`dag_schema.loader.load_dag`).

Checks performed
----------------
* top-level keys are known and required keys are present
* ``schema_version`` is supported
* ``graph`` metadata block is well formed
* node ids are unique, non-empty and do not collide with reserved ids
* every node declares exactly one of ``verb`` / ``custom``
* generic verbs are supported and their ``args`` match the verb contract
* custom nodes reference a registered custom node name
* ``context`` entries are well formed (exactly one source)
* ``retry`` / ``timeout`` blocks are well formed
* edges reference existing nodes (or the terminal marker)
* conditional transitions reference existing nodes, known conditions and
  existing route targets
* the entrypoint exists and is not a terminal state
* terminal states exist
* every node is reachable from the entrypoint (warning)
* non-terminal nodes have at least one outgoing edge/route (warning)
* the execution graph is acyclic (cycles are rejected)
* ``layout`` metadata is present but never mixed into execution metadata
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from .conditions import ConditionError, PredicateRegistry, validate_condition
from .types import (
    CONDITIONAL_KEYS,
    CONTEXT_KEYS,
    CONTEXT_SOURCES,
    EDGE_KEYS,
    END,
    GRAPH_METADATA_KEYS,
    NODE_KEYS,
    RETRY_KEYS,
    START,
    SUPPORTED_SCHEMA_VERSIONS,
    TIMEOUT_KEYS,
    TOP_LEVEL_KEYS,
    as_list,
    normalize_target,
)
from .verbs import is_supported_verb, list_verbs, validate_verb_args

#: Keys that are allowed inside the ``layout`` block.
LAYOUT_KEYS: Tuple[str, ...] = ("nodes", "edges", "groups", "viewport", "metadata")

#: Keys that are allowed on a layout node entry.
LAYOUT_NODE_KEYS: Tuple[str, ...] = ("x", "y", "width", "height", "group", "collapsed", "color")

#: Keys that are allowed on a layout edge entry.
LAYOUT_EDGE_KEYS: Tuple[str, ...] = ("style", "color", "width", "label_position", "waypoints")

#: Keys that are allowed on a layout group entry.
LAYOUT_GROUP_KEYS: Tuple[str, ...] = ("label", "color", "collapsed", "parent")

#: Keys that are allowed on the layout viewport entry.
LAYOUT_VIEWPORT_KEYS: Tuple[str, ...] = ("x", "y", "zoom")

#: Reserved node ids that may not be used as real node ids.
RESERVED_NODE_IDS: Tuple[str, ...] = (END, START)


@dataclass(frozen=True)
class ValidationIssue:
    """A single schema problem, with a JSON-pointer-ish location."""

    path: str
    message: str
    severity: str = "error"

    def __str__(self) -> str:
        return f"[{self.severity}] {self.path}: {self.message}"

    def to_dict(self) -> Dict[str, str]:
        return {"path": self.path, "message": self.message, "severity": self.severity}


@dataclass
class ValidationResult:
    """Aggregate result of validating a raw DAG document."""

    issues: List[ValidationIssue] = field(default_factory=list)

    @property
    def errors(self) -> List[ValidationIssue]:
        return [i for i in self.issues if i.severity == "error"]

    @property
    def warnings(self) -> List[ValidationIssue]:
        return [i for i in self.issues if i.severity == "warning"]

    @property
    def ok(self) -> bool:
        return not self.errors

    def add(self, path: str, message: str, severity: str = "error") -> None:
        self.issues.append(ValidationIssue(path=path, message=message, severity=severity))

    def extend(self, other: "ValidationResult") -> None:
        self.issues.extend(other.issues)

    def format(self) -> str:
        if not self.issues:
            return "DAG document is valid."
        return "\n".join(str(i) for i in self.issues)


class DagValidationError(ValueError):
    """Raised when a DAG document fails validation."""

    def __init__(self, result: ValidationResult) -> None:
        self.result = result
        super().__init__("Invalid DAG document:\n" + result.format())


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _unknown_keys(
    mapping: Mapping[str, Any], allowed: Sequence[str], path: str, result: ValidationResult
) -> None:
    for key in mapping:
        if key not in allowed:
            result.add(f"{path}.{key}", f"unknown key {key!r} (allowed: {list(allowed)})")


def _require_mapping(value: Any, path: str, result: ValidationResult) -> Optional[Mapping[str, Any]]:
    if not isinstance(value, Mapping):
        result.add(path, f"expected a mapping, got {type(value).__name__}")
        return None
    return value


def _require_str(value: Any, path: str, result: ValidationResult) -> Optional[str]:
    if not isinstance(value, str) or not value.strip():
        result.add(path, f"expected a non-empty string, got {value!r}")
        return None
    return value.strip()


def _require_number(value: Any, path: str, result: ValidationResult) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        result.add(path, f"expected a number, got {value!r}")
        return None
    return float(value)


# ---------------------------------------------------------------------------
# Section validators
# ---------------------------------------------------------------------------
def _validate_top_level(doc: Mapping[str, Any], result: ValidationResult) -> None:
    _unknown_keys(doc, TOP_LEVEL_KEYS, "$", result)
    for required in ("schema_version", "graph", "entrypoint", "nodes"):
        if required not in doc:
            result.add(f"$.{required}", "required key is missing")

    version = doc.get("schema_version")
    if version is not None:
        if isinstance(version, bool) or not isinstance(version, int):
            result.add("$.schema_version", f"expected an integer, got {version!r}")
        elif version not in SUPPORTED_SCHEMA_VERSIONS:
            result.add(
                "$.schema_version",
                f"unsupported schema version {version}; supported: {list(SUPPORTED_SCHEMA_VERSIONS)}",
            )


def _validate_graph_metadata(doc: Mapping[str, Any], result: ValidationResult) -> None:
    graph = doc.get("graph")
    if graph is None:
        return
    mapping = _require_mapping(graph, "$.graph", result)
    if mapping is None:
        return
    _unknown_keys(mapping, GRAPH_METADATA_KEYS, "$.graph", result)
    _require_str(mapping.get("id"), "$.graph.id", result)
    if "tags" in mapping and not isinstance(mapping["tags"], (list, tuple)):
        result.add("$.graph.tags", "expected a list of strings")
    if "interactive" in mapping and not isinstance(mapping["interactive"], bool):
        result.add("$.graph.interactive", "expected a boolean")
    if "metadata" in mapping and not isinstance(mapping["metadata"], Mapping):
        result.add("$.graph.metadata", "expected a mapping")


def _validate_context(
    node_id: str, context: Any, result: ValidationResult
) -> None:
    path = f"$.nodes[{node_id}].context"
    if context is None:
        return
    if not isinstance(context, (list, tuple)):
        result.add(path, "expected a list of context entries")
        return
    for idx, entry in enumerate(context):
        entry_path = f"{path}[{idx}]"
        mapping = _require_mapping(entry, entry_path, result)
        if mapping is None:
            continue
        _unknown_keys(mapping, CONTEXT_KEYS, entry_path, result)
        sources = [k for k in CONTEXT_SOURCES if mapping.get(k) is not None]
        if len(sources) != 1:
            result.add(
                entry_path,
                "exactly one of 'file', 'text', 'state_key' or 'blob' must be set "
                f"(found: {sources or 'none'})",
            )
        for key in ("file", "text", "state_key", "blob", "role", "label"):
            if key in mapping and mapping[key] is not None and not isinstance(mapping[key], str):
                result.add(f"{entry_path}.{key}", "expected a string")
        if "optional" in mapping and not isinstance(mapping["optional"], bool):
            result.add(f"{entry_path}.optional", "expected a boolean")


def _validate_retry(node_id: str, retry: Any, result: ValidationResult) -> None:
    path = f"$.nodes[{node_id}].retry"
    if retry is None:
        return
    mapping = _require_mapping(retry, path, result)
    if mapping is None:
        return
    _unknown_keys(mapping, RETRY_KEYS, path, result)
    if "max_attempts" in mapping:
        attempts = mapping["max_attempts"]
        if isinstance(attempts, bool) or not isinstance(attempts, int) or attempts < 1:
            result.add(f"{path}.max_attempts", "expected an integer >= 1")
    for key in ("backoff_seconds", "backoff_multiplier"):
        if key in mapping:
            _require_number(mapping[key], f"{path}.{key}", result)
    if "on_exhausted" in mapping and mapping["on_exhausted"] is not None:
        if not isinstance(mapping["on_exhausted"], str):
            result.add(f"{path}.on_exhausted", "expected a route key string")


def _validate_timeout(node_id: str, timeout: Any, result: ValidationResult) -> None:
    path = f"$.nodes[{node_id}].timeout"
    if timeout is None:
        return
    mapping = _require_mapping(timeout, path, result)
    if mapping is None:
        return
    _unknown_keys(mapping, TIMEOUT_KEYS, path, result)
    if "seconds" not in mapping:
        result.add(f"{path}.seconds", "required key is missing")
    else:
        seconds = _require_number(mapping["seconds"], f"{path}.seconds", result)
        if seconds is not None and seconds <= 0:
            result.add(f"{path}.seconds", "expected a positive number")
    if "on_timeout" in mapping and mapping["on_timeout"] is not None:
        if not isinstance(mapping["on_timeout"], str):
            result.add(f"{path}.on_timeout", "expected a route key string")


def _validate_nodes(
    doc: Mapping[str, Any],
    result: ValidationResult,
    custom_nodes: Optional[Mapping[str, Any]],
) -> Set[str]:
    """Validate the node list and return the set of declared node ids."""
    nodes = doc.get("nodes")
    node_ids: Set[str] = set()
    if nodes is None:
        return node_ids
    if not isinstance(nodes, (list, tuple)):
        result.add("$.nodes", "expected a list of node definitions")
        return node_ids

    for idx, raw in enumerate(nodes):
        path = f"$.nodes[{idx}]"
        mapping = _require_mapping(raw, path, result)
        if mapping is None:
            continue
        _unknown_keys(mapping, NODE_KEYS, path, result)

        node_id = _require_str(mapping.get("id"), f"{path}.id", result)
        if node_id is None:
            continue
        if node_id in RESERVED_NODE_IDS:
            result.add(f"{path}.id", f"node id {node_id!r} is reserved")
        if node_id in node_ids:
            result.add(f"{path}.id", f"duplicate node id {node_id!r}")
        node_ids.add(node_id)

        verb = mapping.get("verb")
        custom = mapping.get("custom")
        if verb is None and custom is None:
            result.add(path, "node must declare either 'verb' or 'custom'")
        elif verb is not None and custom is not None:
            result.add(path, "node must declare only one of 'verb' or 'custom'")

        if verb is not None:
            if not isinstance(verb, str):
                result.add(f"{path}.verb", "expected a string")
            elif not is_supported_verb(verb):
                result.add(
                    f"{path}.verb",
                    f"unknown verb {verb!r}; supported verbs: {list(list_verbs())}",
                )
            else:
                args = mapping.get("args") or {}
                if not isinstance(args, Mapping):
                    result.add(f"{path}.args", "expected a mapping")
                else:
                    for problem in validate_verb_args(verb, args):
                        result.add(f"{path}.args", problem)

        if custom is not None:
            if not isinstance(custom, str):
                result.add(f"{path}.custom", "expected a string")
            elif custom_nodes is not None and custom not in custom_nodes:
                result.add(
                    f"{path}.custom",
                    f"unknown custom node {custom!r}; registered: {sorted(custom_nodes)}",
                )

        if "terminal" in mapping and not isinstance(mapping["terminal"], bool):
            result.add(f"{path}.terminal", "expected a boolean")
        if "metadata" in mapping and not isinstance(mapping["metadata"], Mapping):
            result.add(f"{path}.metadata", "expected a mapping")

        _validate_context(node_id, mapping.get("context"), result)
        _validate_retry(node_id, mapping.get("retry"), result)
        _validate_timeout(node_id, mapping.get("timeout"), result)

    return node_ids


def _validate_edges(
    doc: Mapping[str, Any], node_ids: Set[str], result: ValidationResult
) -> None:
    edges = doc.get("edges")
    if edges is None:
        return
    if not isinstance(edges, (list, tuple)):
        result.add("$.edges", "expected a list of edge definitions")
        return
    for idx, raw in enumerate(edges):
        path = f"$.edges[{idx}]"
        mapping = _require_mapping(raw, path, result)
        if mapping is None:
            continue
        _unknown_keys(mapping, EDGE_KEYS, path, result)
        source = _require_str(mapping.get("from"), f"{path}.from", result)
        target = _require_str(mapping.get("to"), f"{path}.to", result)
        if source is not None and source not in node_ids:
            result.add(f"{path}.from", f"unknown source node {source!r}")
        if target is not None:
            normalized = normalize_target(target)
            if normalized != END and normalized not in node_ids:
                result.add(f"{path}.to", f"unknown target node {target!r}")


def _validate_conditionals(
    doc: Mapping[str, Any],
    node_ids: Set[str],
    result: ValidationResult,
    registry: Optional[PredicateRegistry],
) -> None:
    conditionals = doc.get("conditionals")
    if conditionals is None:
        return
    if not isinstance(conditionals, (list, tuple)):
        result.add("$.conditionals", "expected a list of conditional transitions")
        return
    for idx, raw in enumerate(conditionals):
        path = f"$.conditionals[{idx}]"
        mapping = _require_mapping(raw, path, result)
        if mapping is None:
            continue
        _unknown_keys(mapping, CONDITIONAL_KEYS, path, result)

        source = _require_str(mapping.get("from"), f"{path}.from", result)
        if source is not None and source not in node_ids:
            result.add(f"{path}.from", f"unknown source node {source!r}")

        condition = mapping.get("condition")
        if condition is None:
            result.add(f"{path}.condition", "required key is missing")
        elif not isinstance(condition, str):
            result.add(f"{path}.condition", "expected a string")
        else:
            try:
                validate_condition(condition, registry)
            except ConditionError as exc:
                result.add(f"{path}.condition", str(exc))

        routes = mapping.get("routes")
        if routes is None:
            result.add(f"{path}.routes", "required key is missing")
        elif not isinstance(routes, Mapping):
            result.add(f"{path}.routes", "expected a mapping of route key -> node id")
        elif not routes:
            result.add(f"{path}.routes", "must declare at least one route")
        else:
            for key, target in routes.items():
                if not isinstance(target, str):
                    result.add(f"{path}.routes.{key}", "expected a node id string")
                    continue
                normalized = normalize_target(target)
                if normalized != END and normalized not in node_ids:
                    result.add(f"{path}.routes.{key}", f"unknown target node {target!r}")

        default = mapping.get("default")
        if default is not None:
            if not isinstance(default, str):
                result.add(f"{path}.default", "expected a node id string")
            else:
                normalized = normalize_target(default)
                if normalized != END and normalized not in node_ids:
                    result.add(f"{path}.default", f"unknown target node {default!r}")


def _validate_entrypoint_and_terminals(
    doc: Mapping[str, Any], node_ids: Set[str], result: ValidationResult
) -> None:
    entrypoint = doc.get("entrypoint")
    if entrypoint is not None:
        if not isinstance(entrypoint, str):
            result.add("$.entrypoint", "expected a node id string")
        elif entrypoint not in node_ids:
            result.add("$.entrypoint", f"unknown entrypoint node {entrypoint!r}")

    terminals = doc.get("terminal_states")
    if terminals is None:
        return
    if not isinstance(terminals, (list, tuple)):
        result.add("$.terminal_states", "expected a list of node ids")
        return
    for idx, terminal in enumerate(terminals):
        if not isinstance(terminal, str):
            result.add(f"$.terminal_states[{idx}]", "expected a node id string")
        elif normalize_target(terminal) != END and terminal not in node_ids:
            result.add(f"$.terminal_states[{idx}]", f"unknown terminal node {terminal!r}")


def _validate_layout(doc: Mapping[str, Any], node_ids: Set[str], result: ValidationResult) -> None:
    layout = doc.get("layout")
    if layout is None:
        return
    mapping = _require_mapping(layout, "$.layout", result)
    if mapping is None:
        return
    _unknown_keys(mapping, LAYOUT_KEYS, "$.layout", result)

    nodes = mapping.get("nodes")
    if nodes is not None:
        if not isinstance(nodes, Mapping):
            result.add("$.layout.nodes", "expected a mapping of node id -> layout")
        else:
            for node_id, entry in nodes.items():
                path = f"$.layout.nodes.{node_id}"
                if node_id not in node_ids:
                    result.add(path, f"layout references unknown node {node_id!r}")
                entry_map = _require_mapping(entry, path, result)
                if entry_map is None:
                    continue
                _unknown_keys(entry_map, LAYOUT_NODE_KEYS, path, result)
                for key in ("x", "y"):
                    if key in entry_map:
                        _require_number(entry_map[key], f"{path}.{key}", result)

    edges = mapping.get("edges")
    if edges is not None and not isinstance(edges, (list, Mapping)):
        result.add("$.layout.edges", "expected a list or mapping of edge layout entries")

    groups = mapping.get("groups")
    if groups is not None:
        if not isinstance(groups, Mapping):
            result.add("$.layout.groups", "expected a mapping of group id -> layout")
        else:
            for group_id, entry in groups.items():
                path = f"$.layout.groups.{group_id}"
                entry_map = _require_mapping(entry, path, result)
                if entry_map is None:
                    continue
                _unknown_keys(entry_map, LAYOUT_GROUP_KEYS, path, result)

    viewport = mapping.get("viewport")
    if viewport is not None:
        viewport_map = _require_mapping(viewport, "$.layout.viewport", result)
        if viewport_map is not None:
            _unknown_keys(viewport_map, LAYOUT_VIEWPORT_KEYS, "$.layout.viewport", result)


def _execution_adjacency(doc: Mapping[str, Any]) -> Dict[str, List[str]]:
    """Build the execution adjacency list (edges + conditional routes)."""
    adjacency: Dict[str, List[str]] = {}
    for raw in as_list(doc.get("edges")):
        if not isinstance(raw, Mapping):
            continue
        source = raw.get("from")
        target = normalize_target(raw.get("to"))
        if isinstance(source, str) and target != END:
            adjacency.setdefault(source, []).append(target)
    for raw in as_list(doc.get("conditionals")):
        if not isinstance(raw, Mapping):
            continue
        source = raw.get("from")
        if not isinstance(source, str):
            continue
        targets: List[str] = []
        routes = raw.get("routes")
        if isinstance(routes, Mapping):
            targets.extend(normalize_target(t) for t in routes.values())
        if raw.get("default") is not None:
            targets.append(normalize_target(raw.get("default")))
        for target in targets:
            if target != END:
                adjacency.setdefault(source, []).append(target)
    return adjacency


def _nodes_with_outgoing(doc: Mapping[str, Any]) -> Set[str]:
    """Return node ids that declare at least one outgoing transition.

    Unlike :func:`_execution_adjacency`, transitions to the terminal marker
    ``END`` count here: a node whose only edge/route goes to ``END`` is a
    legitimate terminal, not a dead end.
    """
    sources: Set[str] = set()
    for raw in as_list(doc.get("edges")):
        if isinstance(raw, Mapping) and isinstance(raw.get("from"), str):
            sources.add(raw["from"].strip())
    for raw in as_list(doc.get("conditionals")):
        if not isinstance(raw, Mapping):
            continue
        source = raw.get("from")
        if not isinstance(source, str):
            continue
        routes = raw.get("routes")
        has_route = isinstance(routes, Mapping) and bool(routes)
        if has_route or raw.get("default") is not None:
            sources.add(source.strip())
    return sources


def find_cycles(doc: Mapping[str, Any]) -> List[List[str]]:
    """Return a list of cycles (each a list of node ids) in the execution graph."""
    adjacency = _execution_adjacency(doc)
    cycles: List[List[str]] = []
    seen_cycles: Set[Tuple[str, ...]] = set()
    WHITE, GREY, BLACK = 0, 1, 2
    color: Dict[str, int] = {}
    stack: List[str] = []

    def visit(node: str) -> None:
        color[node] = GREY
        stack.append(node)
        for neighbour in adjacency.get(node, []):
            state = color.get(neighbour, WHITE)
            if state == GREY:
                start = stack.index(neighbour)
                cycle = tuple(stack[start:] + [neighbour])
                if cycle not in seen_cycles:
                    seen_cycles.add(cycle)
                    cycles.append(list(cycle))
            elif state == WHITE:
                visit(neighbour)
        stack.pop()
        color[node] = BLACK

    for node in list(adjacency):
        if color.get(node, WHITE) == WHITE:
            visit(node)
    return cycles


def reachable_nodes(doc: Mapping[str, Any]) -> Set[str]:
    """Return the set of node ids reachable from ``entrypoint``.

    Traversal follows both unconditional edges and conditional routes (the
    ``routes`` values and ``default``).  The terminal marker ``END`` is never
    included.  When ``entrypoint`` is missing or unknown the result is empty.
    """
    entrypoint = doc.get("entrypoint")
    if not isinstance(entrypoint, str) or not entrypoint.strip():
        return set()
    entrypoint = entrypoint.strip()

    adjacency = _execution_adjacency(doc)
    declared = {
        str(raw.get("id")).strip()
        for raw in as_list(doc.get("nodes"))
        if isinstance(raw, Mapping) and raw.get("id") is not None
    }
    if entrypoint not in declared:
        return set()

    seen: Set[str] = set()
    stack: List[str] = [entrypoint]
    while stack:
        node = stack.pop()
        if node in seen or node == END:
            continue
        seen.add(node)
        for neighbour in adjacency.get(node, []):
            if neighbour != END and neighbour not in seen:
                stack.append(neighbour)
    return seen


def _validate_reachability(
    doc: Mapping[str, Any], node_ids: Set[str], result: ValidationResult
) -> None:
    """Warn about unreachable nodes and non-terminal dead-end nodes.

    These are *warnings*, not errors: a pipeline may legitimately contain a
    node that is only wired up by a later compiler pass, and the sample
    orchestrator pipeline relies on conditional routes that the compiler
    resolves.  Surfacing them early still catches the common mistakes of a
    node that can never run or a node that silently ends the run.
    """
    if not node_ids:
        return

    reachable = reachable_nodes(doc)
    for node_id in sorted(node_ids - reachable):
        result.add(
            f"$.nodes[{node_id}]",
            f"node {node_id!r} is not reachable from entrypoint "
            f"{doc.get('entrypoint')!r}",
            severity="warning",
        )

    # A node is a dead end when it has no outgoing edge/route (including to
    # ``END``) and is neither declared terminal nor listed in
    # ``terminal_states``.
    with_outgoing = _nodes_with_outgoing(doc)
    terminals = {
        normalize_target(t) for t in as_list(doc.get("terminal_states"))
    }
    terminal_flags = {
        str(raw.get("id")).strip()
        for raw in as_list(doc.get("nodes"))
        if isinstance(raw, Mapping) and raw.get("terminal") is True
    }
    for node_id in sorted(node_ids):
        if node_id in terminals or node_id in terminal_flags:
            continue
        if node_id not in with_outgoing:
            result.add(
                f"$.nodes[{node_id}]",
                f"node {node_id!r} has no outgoing edge or route and is not a "
                "terminal state (the run would dead-end here)",
                severity="warning",
            )


def _validate_acyclic(doc: Mapping[str, Any], result: ValidationResult) -> None:
    """Reject cycles in the execution graph.

    Cycles are a hard error by default.  A pipeline may opt in to *bounded*
    loops (e.g. the reviewer -> code_writer retry loop) by declaring
    ``graph.metadata.allow_cycles: true``; in that case cycles are reported as
    warnings so the compiler can still enforce retry limits at runtime.
    """
    graph = doc.get("graph")
    metadata = graph.get("metadata") if isinstance(graph, Mapping) else None
    allow_cycles = (
        bool(metadata.get("allow_cycles", False)) if isinstance(metadata, Mapping) else False
    )
    severity = "warning" if allow_cycles else "error"
    for cycle in find_cycles(doc):
        result.add(
            "$.edges",
            "execution graph contains a cycle: " + " -> ".join(cycle),
            severity=severity,
        )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def validate_dag_document(
    doc: Any,
    *,
    registry: Optional[PredicateRegistry] = None,
    custom_nodes: Optional[Mapping[str, Any]] = None,
    allow_cycles: bool = False,
) -> ValidationResult:
    """Validate a raw YAML DAG document and return a :class:`ValidationResult`.

    ``registry`` supplies the named predicates available to conditions.
    ``custom_nodes`` maps registered custom node names to their specs; when
    provided, unknown ``custom:`` references are rejected.
    """
    result = ValidationResult()
    if not isinstance(doc, Mapping):
        result.add("$", f"expected a mapping at the document root, got {type(doc).__name__}")
        return result

    _validate_top_level(doc, result)
    _validate_graph_metadata(doc, result)
    node_ids = _validate_nodes(doc, result, custom_nodes)
    _validate_edges(doc, node_ids, result)
    _validate_conditionals(doc, node_ids, result, registry)
    _validate_entrypoint_and_terminals(doc, node_ids, result)
    _validate_layout(doc, node_ids, result)
    _validate_reachability(doc, node_ids, result)
    if not allow_cycles:
        _validate_acyclic(doc, result)
    return result
