"""UI-facing JSON contract for the YAML DAG pipeline (frontend-editable).

The YAML document in :mod:`dag_schema.types` is the *canonical* pipeline
format.  A drag-and-drop editor needs a JSON shape that is convenient to load,
mutate and save, and it must be impossible for a canvas edit to silently change
execution semantics.  This module defines that shape.

Two blocks, never mixed
-----------------------
Every UI document has exactly two top-level blocks:

``execution``
    The execution metadata, derived from the YAML document with the ``layout``
    key stripped.  It is byte-for-byte the YAML execution payload (graph
    metadata, entrypoint, nodes, edges, conditionals, terminal states), so
    saving it back reproduces the same runtime behaviour.

``layout``
    Cosmetic metadata only: node coordinates/sizes, visual groups, node and
    edge labels, edge styling, viewport and editor bookkeeping.  The runtime
    never reads it (see :mod:`dag_schema.layout`).

UI document shape (``ui_schema_version: 1``)
--------------------------------------------
.. code-block:: json

    {
      "ui_schema_version": 1,
      "schema_version": 1,
      "execution": {
        "schema_version": 1,
        "graph": {"id": "orchestrator", "name": "Agentic Orchestrator", ...},
        "entrypoint": "groomer",
        "nodes": [{"id": "groomer", "custom": "groomer", "label": "Backlog Groomer", ...}],
        "edges": [{"from": "groomer", "to": "human_review", "label": null}],
        "conditionals": [{"from": "human_review", "condition": "groomer_approved",
                          "routes": {"approved": "planner", "rejected": "groomer"},
                          "default": null}],
        "terminal_states": ["__end__"]
      },
      "layout": {
        "viewport": {"x": 0, "y": 0, "zoom": 1.0},
        "groups": {"grooming": {"id": "grooming", "label": "Backlog grooming",
                                "color": "#f5c542", "collapsed": false, "parent": null}},
        "nodes": {"groomer": {"x": 80, "y": 120, "width": null, "height": null,
                              "group": "grooming", "collapsed": false, "color": null}},
        "edges": [{"from": "groomer", "to": "human_review", "style": "solid",
                   "color": null, "width": null, "label_position": null,
                   "waypoints": []}],
        "metadata": {"editor": "dag-editor", "revision": 2}
      }
    }

Save format
-----------
The frontend saves the *same* document back.  :func:`parse_ui_document`
normalizes it and :func:`validate_ui_document` applies the backend rules
(see :mod:`dag_schema.ui_validation`).  :func:`ui_document_to_yaml_doc` turns a
validated UI document back into the canonical YAML mapping, so the round trip
``YAML -> UI JSON -> YAML`` preserves execution semantics exactly.

Design rules
------------
1. **Execution is opaque to the editor.**  The UI may reorder nodes, move them
   on the canvas, relabel them and restyle edges; it may not invent verbs,
   drop required args or rewire routes without the backend re-validating the
   execution block with :func:`dag_schema.validator.validate_dag_document`.
2. **Layout is additive.**  Missing layout entries are filled in
   deterministically (:func:`dag_schema.layout.layout_for_dag`), so a pipeline
   authored in YAML still opens in the editor.
3. **Stale layout is reported, not fatal.**  Layout entries that reference
   nodes/edges that no longer exist are dropped with a warning so a deleted
   node does not block a save.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .layout import Layout, layout_for_dag
from .types import Dag

#: Version of the UI document envelope (independent of the pipeline schema).
UI_SCHEMA_VERSION = 1

#: Top-level keys allowed in a UI document.
UI_DOCUMENT_KEYS: Tuple[str, ...] = (
    "ui_schema_version",
    "schema_version",
    "execution",
    "layout",
)

#: Keys allowed inside the ``execution`` block (mirrors the YAML top level
#: minus ``layout``).
UI_EXECUTION_KEYS: Tuple[str, ...] = (
    "schema_version",
    "graph",
    "entrypoint",
    "nodes",
    "edges",
    "conditionals",
    "terminal_states",
)

#: Edge style values the editor may emit.
EDGE_STYLES: Tuple[str, ...] = ("solid", "dashed", "dotted")

#: Where an edge label may be anchored.
EDGE_LABEL_POSITIONS: Tuple[str, ...] = ("start", "middle", "end")


@dataclass(frozen=True)
class UiNode:
    """A node as the editor sees it: execution data + layout data."""

    id: str
    kind: str
    verb: Optional[str] = None
    custom: Optional[str] = None
    label: Optional[str] = None
    description: Optional[str] = None
    args: Dict[str, Any] = field(default_factory=dict)
    context_roles: Tuple[str, ...] = ()
    retry: Optional[Dict[str, Any]] = None
    timeout: Optional[Dict[str, Any]] = None
    terminal: bool = False
    metadata: Dict[str, Any] = field(default_factory=dict)
    layout: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "verb": self.verb,
            "custom": self.custom,
            "label": self.label,
            "description": self.description,
            "args": dict(self.args),
            "context_roles": list(self.context_roles),
            "retry": dict(self.retry) if self.retry else None,
            "timeout": dict(self.timeout) if self.timeout else None,
            "terminal": self.terminal,
            "metadata": dict(self.metadata),
            "layout": dict(self.layout),
        }


@dataclass(frozen=True)
class UiEdge:
    """An edge as the editor sees it: execution data + layout data."""

    source: str
    target: str
    kind: str = "edge"
    label: Optional[str] = None
    condition: Optional[str] = None
    routes: Dict[str, str] = field(default_factory=dict)
    default: Optional[str] = None
    layout: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "from": self.source,
            "to": self.target,
            "kind": self.kind,
            "label": self.label,
            "condition": self.condition,
            "routes": dict(self.routes),
            "default": self.default,
            "layout": dict(self.layout),
        }


@dataclass(frozen=True)
class UiDocument:
    """The complete frontend-editable document."""

    execution: Dict[str, Any]
    layout: Layout
    ui_schema_version: int = UI_SCHEMA_VERSION
    schema_version: int = 1

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ui_schema_version": self.ui_schema_version,
            "schema_version": self.schema_version,
            "execution": dict(self.execution),
            "layout": self.layout.to_dict(),
        }

    def nodes(self) -> Tuple[UiNode, ...]:
        return tuple(_ui_node(raw, self.layout) for raw in self.execution.get("nodes") or ())

    def edges(self) -> Tuple[UiEdge, ...]:
        return tuple(_ui_edges(self.execution, self.layout))

    def node(self, node_id: str) -> UiNode:
        for node in self.nodes():
            if node.id == node_id:
                return node
        raise KeyError(f"Unknown node id: {node_id!r}")


# ---------------------------------------------------------------------------
# Projection: YAML document -> UI document
# ---------------------------------------------------------------------------
def build_ui_document(
    doc: Mapping[str, Any],
    *,
    dag: Optional[Dag] = None,
    layout: Optional[Layout] = None,
) -> UiDocument:
    """Project a raw YAML DAG document into a :class:`UiDocument`.

    ``doc`` is the mapping produced by ``yaml.safe_load``.  The ``layout`` key
    is split off into the UI layout block; everything else becomes the
    ``execution`` block verbatim.  When ``layout`` is not supplied it is read
    from ``doc`` and completed with :func:`dag_schema.layout.layout_for_dag`
    so every node has coordinates.
    """
    if not isinstance(doc, Mapping):
        raise UiContractError(
            f"expected a mapping at the document root, got {type(doc).__name__}"
        )
    from .layout import extract_layout

    execution = {k: v for k, v in doc.items() if k != "layout"}
    base_layout = layout if layout is not None else extract_layout(doc)
    resolved_layout = _complete_layout(execution, base_layout, dag)
    return UiDocument(
        execution=execution,
        layout=resolved_layout,
        ui_schema_version=UI_SCHEMA_VERSION,
        schema_version=int(execution.get("schema_version", 1) or 1),
    )


def ui_document_to_yaml_doc(ui: UiDocument) -> Dict[str, Any]:
    """Return the canonical YAML mapping for a UI document.

    The result is ``execution`` plus the ``layout`` block, i.e. exactly the
    shape :func:`dag_schema.loader.build_dag` consumes.
    """
    if not isinstance(ui, UiDocument):
        raise UiContractError(f"expected a UiDocument, got {type(ui).__name__}")
    merged = {k: v for k, v in ui.execution.items() if k != "layout"}
    merged["layout"] = _layout_to_yaml(ui.layout)
    return merged


def _layout_to_yaml(layout: Layout) -> Dict[str, Any]:
    """Serialize ``layout`` in the canonical YAML shape.

    The YAML layout block is a *sparse* override: a group entry is keyed by its
    id and therefore does not repeat ``id``, and unset node/edge fields are
    omitted rather than written as ``null``.  The UI JSON shape is the fully
    expanded form (see :meth:`Layout.to_dict`); this function converts back so
    a saved document re-validates against :mod:`dag_schema.validator`.
    """
    nodes: Dict[str, Any] = {}
    for node_id, node in layout.nodes.items():
        entry: Dict[str, Any] = {"x": node.x, "y": node.y}
        for key in ("width", "height", "group", "color"):
            value = getattr(node, key)
            if value is not None:
                entry[key] = value
        if node.collapsed:
            entry["collapsed"] = True
        nodes[node_id] = entry

    edges: List[Dict[str, Any]] = []
    for edge in layout.edges:
        entry: Dict[str, Any] = {"from": edge.source, "to": edge.target}
        if edge.style and edge.style != "solid":
            entry["style"] = edge.style
        for key in ("color", "width", "label_position"):
            value = getattr(edge, key)
            if value is not None:
                entry[key] = value
        if edge.waypoints:
            entry["waypoints"] = [list(p) for p in edge.waypoints]
        edges.append(entry)

    groups: Dict[str, Any] = {}
    for group_id, group in layout.groups.items():
        entry: Dict[str, Any] = {}
        for key in ("label", "color", "parent"):
            value = getattr(group, key)
            if value is not None:
                entry[key] = value
        if group.collapsed:
            entry["collapsed"] = True
        groups[group_id] = entry

    return {
        "viewport": layout.viewport.to_dict(),
        "groups": groups,
        "nodes": nodes,
        "edges": edges,
        "metadata": dict(layout.metadata),
    }


def ui_document_from_dag(dag: Dag, layout: Optional[Layout] = None) -> UiDocument:
    """Build a :class:`UiDocument` from a normalized :class:`Dag`."""
    if not isinstance(dag, Dag):
        raise UiContractError(f"expected a Dag, got {type(dag).__name__}")
    execution = dag.to_dict()
    resolved_layout = _complete_layout(execution, layout or Layout(), dag)
    return UiDocument(
        execution=execution,
        layout=resolved_layout,
        ui_schema_version=UI_SCHEMA_VERSION,
        schema_version=dag.schema_version,
    )


# ---------------------------------------------------------------------------
# Save format: UI document -> normalized document
# ---------------------------------------------------------------------------
def parse_ui_document(payload: Any) -> UiDocument:
    """Normalize a frontend save payload into a :class:`UiDocument`.

    Accepts either the full UI envelope (``execution`` + ``layout``) or a bare
    YAML-shaped mapping (``layout`` optional).  Raises :class:`UiContractError`
    when the payload is not a mapping or the envelope is malformed.
    """
    if not isinstance(payload, Mapping):
        raise UiContractError(
            f"expected a mapping at the document root, got {type(payload).__name__}"
        )
    from .layout import extract_layout

    if "execution" in payload:
        unknown = [k for k in payload if k not in UI_DOCUMENT_KEYS]
        if unknown:
            raise UiContractError(
                f"unknown top-level UI keys {unknown}; allowed: {list(UI_DOCUMENT_KEYS)}"
            )
        execution = payload.get("execution")
        if not isinstance(execution, Mapping):
            raise UiContractError(
                f"'execution' must be a mapping, got {type(execution).__name__}"
            )
        unknown_exec = [k for k in execution if k not in UI_EXECUTION_KEYS]
        if unknown_exec:
            raise UiContractError(
                f"unknown execution keys {unknown_exec}; allowed: {list(UI_EXECUTION_KEYS)}"
            )
        raw_layout = payload.get("layout")
        ui_version = payload.get("ui_schema_version", UI_SCHEMA_VERSION)
        if isinstance(ui_version, bool) or not isinstance(ui_version, int):
            raise UiContractError(
                f"'ui_schema_version' must be an integer, got {ui_version!r}"
            )
        if ui_version != UI_SCHEMA_VERSION:
            raise UiContractError(
                f"unsupported ui_schema_version {ui_version}; "
                f"supported: {UI_SCHEMA_VERSION}"
            )
        layout_doc: Mapping[str, Any] = {"layout": raw_layout} if raw_layout is not None else {}
        execution = dict(execution)
    else:
        # Bare YAML-shaped document: split the layout key off.
        execution = {k: v for k, v in payload.items() if k != "layout"}
        layout_doc = payload
        ui_version = UI_SCHEMA_VERSION

    layout = extract_layout(layout_doc)
    resolved_layout = _complete_layout(execution, layout, None)
    return UiDocument(
        execution=execution,
        layout=resolved_layout,
        ui_schema_version=ui_version,
        schema_version=int(execution.get("schema_version", 1) or 1),
    )


class UiContractError(ValueError):
    """Raised when a UI payload cannot be interpreted as a UI document."""


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------
def _declared_node_ids(execution: Mapping[str, Any]) -> Tuple[str, ...]:
    """Return the node ids declared in an execution block, in document order."""
    ids: List[str] = []
    for raw in execution.get("nodes") or ():
        if isinstance(raw, Mapping) and raw.get("id") is not None:
            ids.append(str(raw["id"]).strip())
    return tuple(ids)


def _complete_layout(
    execution: Mapping[str, Any],
    layout: Layout,
    dag: Optional[Dag],
) -> Layout:
    """Fill in missing node coordinates and drop stale layout entries.

    * Nodes without a layout entry get a deterministic left-to-right placement
      (via :func:`dag_schema.layout.layout_for_dag` when a ``Dag`` is
      available, otherwise a simple index-based placement).
    * Layout entries for nodes that no longer exist are dropped so a deleted
      node does not block a save.
    * Edge layout entries whose endpoints no longer exist are dropped.
    """
    node_ids = _declared_node_ids(execution)
    known = set(node_ids)

    if dag is not None:
        completed = layout_for_dag(dag, layout)
        nodes = {k: v for k, v in completed.nodes.items() if k in known}
        base = completed
    else:
        nodes = {k: v for k, v in layout.nodes.items() if k in known}
        for index, node_id in enumerate(node_ids):
            if node_id not in nodes:
                from .layout import NodeLayout

                nodes[node_id] = NodeLayout(x=80.0 + index * 240.0, y=120.0)
        base = layout

    edges = tuple(
        e for e in base.edges if e.source in known and (e.target in known or e.target == "__end__")
    )
    groups = dict(base.groups)
    return Layout(
        nodes=nodes,
        edges=edges,
        groups=groups,
        viewport=base.viewport,
        metadata=dict(base.metadata),
    )


def _ui_node(raw: Mapping[str, Any], layout: Layout) -> UiNode:
    node_id = str(raw.get("id", "")).strip()
    verb = raw.get("verb")
    custom = raw.get("custom")
    context_roles: List[str] = []
    for entry in raw.get("context") or ():
        if isinstance(entry, Mapping):
            role = entry.get("role")
            if isinstance(role, str) and role.strip():
                context_roles.append(role.strip())
    node_layout = layout.nodes.get(node_id)
    return UiNode(
        id=node_id,
        kind="custom" if custom is not None else "generic",
        verb=verb,
        custom=custom,
        label=raw.get("label"),
        description=raw.get("description"),
        args=dict(raw.get("args") or {}),
        context_roles=tuple(context_roles),
        retry=dict(raw["retry"]) if isinstance(raw.get("retry"), Mapping) else None,
        timeout=dict(raw["timeout"]) if isinstance(raw.get("timeout"), Mapping) else None,
        terminal=bool(raw.get("terminal", False)),
        metadata=dict(raw.get("metadata") or {}),
        layout=node_layout.to_dict() if node_layout is not None else {},
    )


def _ui_edges(execution: Mapping[str, Any], layout: Layout) -> List[UiEdge]:
    """Flatten unconditional edges and conditional routes into UI edges.

    A conditional transition produces one :class:`UiEdge` per route (plus one
    for ``default`` when set) so the editor can draw and style each branch
    independently.  ``kind`` distinguishes ``"edge"`` from ``"conditional"``.
    """
    edges: List[UiEdge] = []
    for raw in execution.get("edges") or ():
        if not isinstance(raw, Mapping):
            continue
        source = str(raw.get("from", "")).strip()
        target = str(raw.get("to", "")).strip()
        edges.append(
            UiEdge(
                source=source,
                target=target,
                kind="edge",
                label=raw.get("label"),
                layout=_edge_layout_for(layout, source, target),
            )
        )
    for raw in execution.get("conditionals") or ():
        if not isinstance(raw, Mapping):
            continue
        source = str(raw.get("from", "")).strip()
        condition = raw.get("condition")
        routes = raw.get("routes") or {}
        if isinstance(routes, Mapping):
            for key, target in routes.items():
                target_str = str(target).strip()
                edges.append(
                    UiEdge(
                        source=source,
                        target=target_str,
                        kind="conditional",
                        label=str(key),
                        condition=str(condition) if condition is not None else None,
                        routes={str(key): target_str},
                        layout=_edge_layout_for(layout, source, target_str),
                    )
                )
        default = raw.get("default")
        if default is not None:
            target_str = str(default).strip()
            edges.append(
                UiEdge(
                    source=source,
                    target=target_str,
                    kind="conditional",
                    label="default",
                    condition=str(condition) if condition is not None else None,
                    routes={},
                    default=target_str,
                    layout=_edge_layout_for(layout, source, target_str),
                )
            )
    return edges


def _edge_layout_for(layout: Layout, source: str, target: str) -> Dict[str, Any]:
    for edge in layout.edges:
        if edge.source == source and edge.target == target:
            return edge.to_dict()
    return {}


__all__ = [
    "EDGE_LABEL_POSITIONS",
    "EDGE_STYLES",
    "UI_DOCUMENT_KEYS",
    "UI_EXECUTION_KEYS",
    "UI_SCHEMA_VERSION",
    "UiContractError",
    "UiDocument",
    "UiEdge",
    "UiNode",
    "build_ui_document",
    "parse_ui_document",
    "ui_document_from_dag",
    "ui_document_to_yaml_doc",
]
