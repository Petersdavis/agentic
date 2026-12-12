"""UI layout metadata, kept strictly separate from execution metadata.

The YAML document may carry an optional top-level ``layout`` block.  It is
*never* read by the execution path: :func:`dag_schema.loader.build_dag` drops
it, and this module is the only place that understands it.

Layout block shape (schema version 1)
-------------------------------------
.. code-block:: yaml

    layout:
      viewport: {x: 0, y: 0, zoom: 1.0}
      groups:
        grooming: {label: "Backlog grooming", color: "#f5c542"}
      nodes:
        groomer: {x: 80, y: 120, group: grooming}
        planner: {x: 320, y: 120, width: 180, height: 72}
      edges:
        - {from: groomer, to: human_review, style: solid}
      metadata:
        editor: "dag-editor"
        revision: 7

The frontend save format is the same mapping; the backend re-validates it via
:func:`dag_schema.validator.validate_dag_document` and then re-attaches it with
:func:`merge_layout`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .types import Dag

#: Keys that are allowed inside the ``layout`` block.
LAYOUT_KEYS: Tuple[str, ...] = ("nodes", "edges", "groups", "viewport", "metadata")


@dataclass(frozen=True)
class NodeLayout:
    """Position/size of a single node on the canvas."""

    x: float = 0.0
    y: float = 0.0
    width: Optional[float] = None
    height: Optional[float] = None
    group: Optional[str] = None
    collapsed: bool = False
    color: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "x": self.x,
            "y": self.y,
            "width": self.width,
            "height": self.height,
            "group": self.group,
            "collapsed": self.collapsed,
            "color": self.color,
        }


@dataclass(frozen=True)
class EdgeLayout:
    """Styling for a single edge."""

    source: str
    target: str
    style: str = "solid"
    color: Optional[str] = None
    width: Optional[float] = None
    label_position: Optional[str] = None
    waypoints: Tuple[Tuple[float, float], ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "from": self.source,
            "to": self.target,
            "style": self.style,
            "color": self.color,
            "width": self.width,
            "label_position": self.label_position,
            "waypoints": [list(p) for p in self.waypoints],
        }


@dataclass(frozen=True)
class GroupLayout:
    """A visual grouping of nodes (purely cosmetic)."""

    id: str
    label: Optional[str] = None
    color: Optional[str] = None
    collapsed: bool = False
    parent: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "color": self.color,
            "collapsed": self.collapsed,
            "parent": self.parent,
        }


@dataclass(frozen=True)
class Viewport:
    """Canvas viewport state."""

    x: float = 0.0
    y: float = 0.0
    zoom: float = 1.0

    def to_dict(self) -> Dict[str, Any]:
        return {"x": self.x, "y": self.y, "zoom": self.zoom}


@dataclass(frozen=True)
class Layout:
    """The complete UI layout block."""

    nodes: Dict[str, NodeLayout] = field(default_factory=dict)
    edges: Tuple[EdgeLayout, ...] = ()
    groups: Dict[str, GroupLayout] = field(default_factory=dict)
    viewport: Viewport = field(default_factory=Viewport)
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "nodes": {k: v.to_dict() for k, v in self.nodes.items()},
            "edges": [e.to_dict() for e in self.edges],
            "groups": {k: v.to_dict() for k, v in self.groups.items()},
            "viewport": self.viewport.to_dict(),
            "metadata": dict(self.metadata),
        }


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _normalize_node_layout(raw: Mapping[str, Any]) -> NodeLayout:
    return NodeLayout(
        x=_as_float(raw.get("x")),
        y=_as_float(raw.get("y")),
        width=_as_float(raw["width"]) if raw.get("width") is not None else None,
        height=_as_float(raw["height"]) if raw.get("height") is not None else None,
        group=raw.get("group"),
        collapsed=bool(raw.get("collapsed", False)),
        color=raw.get("color"),
    )


def _normalize_edge_layout(raw: Mapping[str, Any]) -> Optional[EdgeLayout]:
    source = raw.get("from")
    target = raw.get("to")
    if source is None or target is None:
        return None
    waypoints: List[Tuple[float, float]] = []
    for point in raw.get("waypoints") or []:
        if isinstance(point, (list, tuple)) and len(point) == 2:
            waypoints.append((_as_float(point[0]), _as_float(point[1])))
    return EdgeLayout(
        source=str(source),
        target=str(target),
        style=str(raw.get("style") or "solid"),
        color=raw.get("color"),
        width=_as_float(raw["width"]) if raw.get("width") is not None else None,
        label_position=raw.get("label_position"),
        waypoints=tuple(waypoints),
    )


def _normalize_group_layout(group_id: str, raw: Mapping[str, Any]) -> GroupLayout:
    return GroupLayout(
        id=group_id,
        label=raw.get("label"),
        color=raw.get("color"),
        collapsed=bool(raw.get("collapsed", False)),
        parent=raw.get("parent"),
    )


def extract_layout(doc: Mapping[str, Any]) -> Layout:
    """Extract the UI layout block from a raw DAG document.

    Returns an empty :class:`Layout` when the document has no ``layout`` key.
    """
    raw = doc.get("layout") if isinstance(doc, Mapping) else None
    if not isinstance(raw, Mapping):
        return Layout()

    nodes: Dict[str, NodeLayout] = {}
    for node_id, entry in (raw.get("nodes") or {}).items():
        if isinstance(entry, Mapping):
            nodes[str(node_id)] = _normalize_node_layout(entry)

    edges: List[EdgeLayout] = []
    raw_edges = raw.get("edges") or []
    if isinstance(raw_edges, Mapping):
        raw_edges = list(raw_edges.values())
    for entry in raw_edges:
        if isinstance(entry, Mapping):
            normalized = _normalize_edge_layout(entry)
            if normalized is not None:
                edges.append(normalized)

    groups: Dict[str, GroupLayout] = {}
    for group_id, entry in (raw.get("groups") or {}).items():
        if isinstance(entry, Mapping):
            groups[str(group_id)] = _normalize_group_layout(str(group_id), entry)

    viewport_raw = raw.get("viewport") or {}
    viewport = Viewport(
        x=_as_float(viewport_raw.get("x")),
        y=_as_float(viewport_raw.get("y")),
        zoom=_as_float(viewport_raw.get("zoom"), 1.0),
    )

    return Layout(
        nodes=nodes,
        edges=tuple(edges),
        groups=groups,
        viewport=viewport,
        metadata=dict(raw.get("metadata") or {}),
    )


def merge_layout(doc: Mapping[str, Any], layout: Layout) -> Dict[str, Any]:
    """Return a copy of ``doc`` with ``layout`` attached under the ``layout`` key.

    Execution keys are copied verbatim; only the ``layout`` key is replaced.
    """
    merged = {k: v for k, v in doc.items() if k != "layout"}
    merged["layout"] = layout.to_dict()
    return merged


def strip_layout(doc: Mapping[str, Any]) -> Dict[str, Any]:
    """Return a copy of ``doc`` with the UI ``layout`` block removed."""
    return {k: v for k, v in doc.items() if k != "layout"}


def layout_for_dag(dag: Dag, layout: Optional[Layout] = None) -> Layout:
    """Return a layout that covers every node in ``dag``.

    Missing nodes get a deterministic left-to-right placement so a freshly
    authored pipeline still renders sensibly in the editor.
    """
    base = layout or Layout()
    nodes = dict(base.nodes)
    for index, node in enumerate(dag.nodes):
        if node.id not in nodes:
            nodes[node.id] = NodeLayout(x=80.0 + index * 240.0, y=120.0)
    return Layout(
        nodes=nodes,
        edges=base.edges,
        groups=base.groups,
        viewport=base.viewport,
        metadata=base.metadata,
    )
