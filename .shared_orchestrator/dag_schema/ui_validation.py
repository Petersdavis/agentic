"""Backend validation rules for the frontend save format.

The editor may send anything; the backend decides what is acceptable.  This
module implements the *save* rules on top of the structural rules already
enforced by :mod:`dag_schema.validator`:

Execution rules (hard errors)
-----------------------------
* the payload must be a well-formed UI document
  (:func:`dag_schema.ui.parse_ui_document`);
* the ``execution`` block must pass
  :func:`dag_schema.validator.validate_dag_document` (unknown verbs, broken
  references, duplicate ids, bad conditions, ...);
* the execution block must not carry a ``layout`` key (layout is not
  execution metadata);
* the execution block must not be empty.

Layout rules (hard errors)
--------------------------
* node coordinates must be finite numbers;
* ``width``/``height`` must be positive when present;
* ``group`` must reference a declared group;
* group ``parent`` must reference a declared group and must not create a
  cycle;
* edge ``style`` must be one of :data:`dag_schema.ui.EDGE_STYLES`;
* edge ``label_position`` must be one of
  :data:`dag_schema.ui.EDGE_LABEL_POSITIONS`;
* edge ``width`` must be positive when present;
* edge ``waypoints`` must be ``[x, y]`` pairs;
* edge layout endpoints must reference existing nodes (or ``__end__``).

Layout rules (warnings)
-----------------------
* layout entries for nodes/edges that no longer exist (dropped on save);
* nodes without a layout entry (auto-placed on save);
* duplicate edge layout entries for the same ``(from, to)`` pair.

The result is a :class:`UiValidationResult` carrying path-prefixed issues plus
the normalized :class:`~dag_schema.ui.UiDocument` so a caller can persist it
immediately when ``ok`` is true.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .conditions import PredicateRegistry
from .types import END
from .ui import (
    EDGE_LABEL_POSITIONS,
    EDGE_STYLES,
    UiContractError,
    UiDocument,
    parse_ui_document,
)
from .validator import ValidationIssue, ValidationResult, validate_dag_document


@dataclass
class UiValidationResult:
    """Aggregate result of validating a frontend save payload."""

    issues: List[ValidationIssue] = field(default_factory=list)
    document: Optional[UiDocument] = None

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

    def extend(self, other: ValidationResult) -> None:
        self.issues.extend(other.issues)

    def format(self) -> str:
        if not self.issues:
            return "UI document is valid."
        return "\n".join(str(i) for i in self.issues)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "issues": [i.to_dict() for i in self.issues],
        }


class UiValidationError(ValueError):
    """Raised when a frontend save payload fails backend validation."""

    def __init__(self, result: UiValidationResult) -> None:
        self.result = result
        super().__init__("Invalid UI document:\n" + result.format())


def validate_ui_document(
    payload: Any,
    *,
    registry: Optional[PredicateRegistry] = None,
    custom_nodes: Optional[Mapping[str, Any]] = None,
    allow_cycles: bool = False,
) -> UiValidationResult:
    """Validate a frontend save payload and return a :class:`UiValidationResult`.

    ``registry`` / ``custom_nodes`` / ``allow_cycles`` are forwarded to
    :func:`dag_schema.validator.validate_dag_document` for the execution block.
    """
    result = UiValidationResult()
    if not isinstance(payload, Mapping):
        result.add("$", f"expected a mapping at the document root, got {type(payload).__name__}")
        return result

    # ``parse_ui_document`` normalizes layout values (e.g. a non-numeric ``x``
    # becomes ``0.0``) and drops stale entries, so the *raw* layout block is
    # validated separately to report the editor's actual mistake instead of
    # silently accepting it.
    raw_layout = payload.get("layout")
    if raw_layout is None and "execution" not in payload:
        raw_layout = payload
    execution_block = payload.get("execution")
    if not isinstance(execution_block, Mapping):
        execution_block = payload if "execution" not in payload else {}
    _validate_raw_layout(raw_layout, result, execution_block)

    try:
        ui = parse_ui_document(payload)
    except UiContractError as exc:
        result.add("$", str(exc))
        return result

    result.document = ui
    execution = ui.execution

    if not execution:
        result.add("$.execution", "execution block is empty")
        return result
    if "layout" in execution:
        result.add(
            "$.execution.layout",
            "layout metadata must not appear inside the execution block",
        )

    # ``allow_cycles`` is an explicit caller override; otherwise the pipeline's
    # own ``graph.metadata.allow_cycles`` opt-in is honoured by the validator.
    execution_result = validate_dag_document(
        execution,
        registry=registry,
        custom_nodes=custom_nodes,
        allow_cycles=allow_cycles,
    )
    for issue in execution_result.issues:
        path = issue.path
        if path == "$":
            path = "$.execution"
        elif path.startswith("$."):
            path = "$.execution" + path[1:]
        result.issues.append(
            ValidationIssue(path=path, message=issue.message, severity=issue.severity)
        )

    _validate_layout(ui, result)
    return result


def load_ui_document(
    payload: Any,
    *,
    registry: Optional[PredicateRegistry] = None,
    custom_nodes: Optional[Mapping[str, Any]] = None,
    allow_cycles: bool = False,
) -> UiDocument:
    """Validate ``payload`` and return the normalized :class:`UiDocument`.

    Raises :class:`UiValidationError` when the payload has any error.
    """
    result = validate_ui_document(
        payload,
        registry=registry,
        custom_nodes=custom_nodes,
        allow_cycles=allow_cycles,
    )
    if not result.ok or result.document is None:
        raise UiValidationError(result)
    return result.document


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------
def _is_number(value: Any) -> bool:
    """Return True for a finite int/float (bools are not numbers here)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def _validate_raw_layout(
    raw_layout: Any,
    result: UiValidationResult,
    execution: Optional[Mapping[str, Any]] = None,
) -> None:
    """Validate the *raw* layout block before normalization hides mistakes."""
    if raw_layout is None:
        return
    if not isinstance(raw_layout, Mapping):
        result.add("$.layout", f"expected a mapping, got {type(raw_layout).__name__}")
        return

    raw_nodes = raw_layout.get("nodes")
    if raw_nodes is not None:
        if not isinstance(raw_nodes, Mapping):
            result.add("$.layout.nodes", "expected a mapping of node id -> layout")
        else:
            for node_id, entry in raw_nodes.items():
                path = f"$.layout.nodes.{node_id}"
                if not isinstance(entry, Mapping):
                    result.add(path, f"expected a mapping, got {type(entry).__name__}")
                    continue
                for key in ("x", "y"):
                    if key in entry and not _is_number(entry[key]):
                        result.add(f"{path}.{key}", f"expected a finite number, got {entry[key]!r}")
                for key in ("width", "height"):
                    if entry.get(key) is None:
                        continue
                    if not _is_number(entry[key]):
                        result.add(f"{path}.{key}", f"expected a finite number, got {entry[key]!r}")
                    elif float(entry[key]) <= 0:
                        result.add(f"{path}.{key}", "expected a positive number")
                if "collapsed" in entry and not isinstance(entry["collapsed"], bool):
                    result.add(f"{path}.collapsed", "expected a boolean")

    raw_edges = raw_layout.get("edges")
    if raw_edges is not None:
        if isinstance(raw_edges, Mapping):
            raw_edges = list(raw_edges.values())
        if not isinstance(raw_edges, (list, tuple)):
            result.add("$.layout.edges", "expected a list of edge layout entries")
        else:
            for index, entry in enumerate(raw_edges):
                path = f"$.layout.edges[{index}]"
                if not isinstance(entry, Mapping):
                    result.add(path, f"expected a mapping, got {type(entry).__name__}")
                    continue
                if entry.get("from") is None or entry.get("to") is None:
                    result.add(path, "edge layout requires 'from' and 'to'")
                if "style" in entry and entry["style"] not in EDGE_STYLES:
                    result.add(
                        f"{path}.style",
                        f"unknown edge style {entry['style']!r}; allowed: {list(EDGE_STYLES)}",
                    )
                if (
                    entry.get("label_position") is not None
                    and entry["label_position"] not in EDGE_LABEL_POSITIONS
                ):
                    result.add(
                        f"{path}.label_position",
                        f"unknown label position {entry['label_position']!r}; "
                        f"allowed: {list(EDGE_LABEL_POSITIONS)}",
                    )
                if entry.get("width") is not None:
                    if not _is_number(entry["width"]):
                        result.add(
                            f"{path}.width", f"expected a finite number, got {entry['width']!r}"
                        )
                    elif float(entry["width"]) <= 0:
                        result.add(f"{path}.width", "expected a positive number")
                waypoints = entry.get("waypoints")
                if waypoints is not None:
                    if not isinstance(waypoints, (list, tuple)):
                        result.add(f"{path}.waypoints", "expected a list of [x, y] pairs")
                    else:
                        for point_index, point in enumerate(waypoints):
                            if (
                                not isinstance(point, (list, tuple))
                                or len(point) != 2
                                or not all(_is_number(v) for v in point)
                            ):
                                result.add(
                                    f"{path}.waypoints[{point_index}]",
                                    f"expected an [x, y] pair of finite numbers, got {point!r}",
                                )

    raw_groups = raw_layout.get("groups")
    if raw_groups is not None and not isinstance(raw_groups, Mapping):
        result.add("$.layout.groups", "expected a mapping of group id -> layout")

    # Stale references are reported here (on the raw block) because
    # ``parse_ui_document`` drops them when normalizing.
    node_ids = {
        str(raw.get("id")).strip()
        for raw in ((execution or {}).get("nodes") or ())
        if isinstance(raw, Mapping) and raw.get("id") is not None
    }
    if node_ids:
        if isinstance(raw_nodes, Mapping):
            for node_id in raw_nodes:
                if node_id not in node_ids:
                    result.add(
                        f"$.layout.nodes.{node_id}",
                        f"layout references unknown node {node_id!r}",
                        severity="warning",
                    )
            for node_id in sorted(node_ids - set(raw_nodes)):
                result.add(
                    f"$.layout.nodes.{node_id}",
                    f"node {node_id!r} has no layout entry; it will be auto-placed",
                    severity="warning",
                )
        if isinstance(raw_edges, (list, tuple)):
            for index, entry in enumerate(raw_edges):
                if not isinstance(entry, Mapping):
                    continue
                for key in ("from", "to"):
                    value = entry.get(key)
                    if value is not None and str(value) not in node_ids | {END}:
                        result.add(
                            f"$.layout.edges[{index}].{key}",
                            f"unknown node {value!r}",
                            severity="warning",
                        )

    raw_viewport = raw_layout.get("viewport")
    if raw_viewport is not None:
        if not isinstance(raw_viewport, Mapping):
            result.add("$.layout.viewport", "expected a mapping")
        else:
            for key in ("x", "y", "zoom"):
                if key in raw_viewport and not _is_number(raw_viewport[key]):
                    result.add(
                        f"$.layout.viewport.{key}",
                        f"expected a finite number, got {raw_viewport[key]!r}",
                    )
            zoom = raw_viewport.get("zoom")
            if _is_number(zoom) and float(zoom) <= 0:
                result.add("$.layout.viewport.zoom", "expected a positive number")


def _validate_layout(ui: UiDocument, result: UiValidationResult) -> None:
    _validate_groups(ui, result)
    _validate_node_layout(ui, result)
    _validate_edge_layout(ui, result)


def _validate_groups(ui: UiDocument, result: UiValidationResult) -> None:
    groups = ui.layout.groups
    for group_id, group in groups.items():
        path = f"$.layout.groups.{group_id}"
        if not isinstance(group_id, str) or not group_id.strip():
            result.add(path, "group id must be a non-empty string")
        if group.parent is not None:
            if group.parent not in groups:
                result.add(path, f"unknown parent group {group.parent!r}")
            elif group.parent == group_id:
                result.add(path, "group cannot be its own parent")

    # Detect parent cycles (a -> b -> a).
    for group_id in groups:
        seen: List[str] = []
        current: Optional[str] = group_id
        while current is not None and current in groups:
            if current in seen:
                result.add(
                    f"$.layout.groups.{group_id}",
                    "group parent chain contains a cycle: " + " -> ".join(seen + [current]),
                )
                break
            seen.append(current)
            current = groups[current].parent


def _validate_node_layout(ui: UiDocument, result: UiValidationResult) -> None:
    node_ids = {
        str(raw.get("id")).strip()
        for raw in ui.execution.get("nodes") or ()
        if isinstance(raw, Mapping) and raw.get("id") is not None
    }
    groups = ui.layout.groups

    for node_id, node_layout in ui.layout.nodes.items():
        path = f"$.layout.nodes.{node_id}"
        if node_id not in node_ids:
            result.add(path, f"layout references unknown node {node_id!r}", severity="warning")
        for key in ("x", "y"):
            value = getattr(node_layout, key)
            if not _is_number(value):
                result.add(f"{path}.{key}", f"expected a finite number, got {value!r}")
        for key in ("width", "height"):
            value = getattr(node_layout, key)
            if value is None:
                continue
            if not _is_number(value):
                result.add(f"{path}.{key}", f"expected a finite number, got {value!r}")
            elif float(value) <= 0:
                result.add(f"{path}.{key}", "expected a positive number")
        if node_layout.group is not None and node_layout.group not in groups:
            result.add(f"{path}.group", f"unknown group {node_layout.group!r}")

    for node_id in sorted(node_ids - set(ui.layout.nodes)):
        result.add(
            f"$.layout.nodes.{node_id}",
            f"node {node_id!r} has no layout entry; it will be auto-placed",
            severity="warning",
        )


def _validate_edge_layout(ui: UiDocument, result: UiValidationResult) -> None:
    node_ids = {
        str(raw.get("id")).strip()
        for raw in ui.execution.get("nodes") or ()
        if isinstance(raw, Mapping) and raw.get("id") is not None
    }
    known = node_ids | {END}
    seen_pairs: Dict[Tuple[str, str], int] = {}

    for index, edge in enumerate(ui.layout.edges):
        path = f"$.layout.edges[{index}]"
        if edge.source not in known:
            result.add(f"{path}.from", f"unknown source node {edge.source!r}", severity="warning")
        if edge.target not in known:
            result.add(f"{path}.to", f"unknown target node {edge.target!r}", severity="warning")
        pair = (edge.source, edge.target)
        if pair in seen_pairs:
            result.add(
                path,
                f"duplicate edge layout for {edge.source!r} -> {edge.target!r} "
                f"(first at index {seen_pairs[pair]})",
                severity="warning",
            )
        else:
            seen_pairs[pair] = index

        if edge.style not in EDGE_STYLES:
            result.add(
                f"{path}.style",
                f"unknown edge style {edge.style!r}; allowed: {list(EDGE_STYLES)}",
            )
        if edge.label_position is not None and edge.label_position not in EDGE_LABEL_POSITIONS:
            result.add(
                f"{path}.label_position",
                f"unknown label position {edge.label_position!r}; "
                f"allowed: {list(EDGE_LABEL_POSITIONS)}",
            )
        if edge.width is not None:
            if not _is_number(edge.width):
                result.add(f"{path}.width", f"expected a finite number, got {edge.width!r}")
            elif float(edge.width) <= 0:
                result.add(f"{path}.width", "expected a positive number")
        for point_index, point in enumerate(edge.waypoints):
            if len(point) != 2 or not all(_is_number(v) for v in point):
                result.add(
                    f"{path}.waypoints[{point_index}]",
                    f"expected an [x, y] pair of finite numbers, got {list(point)!r}",
                )


__all__ = [
    "UiValidationError",
    "UiValidationResult",
    "load_ui_document",
    "validate_ui_document",
]
