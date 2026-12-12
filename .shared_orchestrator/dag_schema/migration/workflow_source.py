"""Extract workflow facts from the current Python LangGraph definition.

This is the *extraction* half of the one-time migration aid.  It reads
``.shared_orchestrator/graph.py`` with :mod:`ast` — it never imports or
executes the module — and records the graph wiring it finds:

* ``add_node(name, ...)`` calls;
* ``add_edge(source, target)`` calls;
* ``add_conditional_edges(source, router, path_map)`` calls, including the
  route keys of the ``path_map`` and the route keys the router helper returns;
* ``set_entry_point(name)`` / ``set_conditional_entry_point(...)``;
* ``END`` targets (normalized to ``__end__``);
* the ``should_continue_*`` routing helpers and the keys they return;
* checkpointer behaviour (``MemorySaver`` only when interactive).

Two source shapes are understood:

1. **Legacy hand-wired graph** — ``create_orchestrator_graph()`` builds a
   ``StateGraph`` directly.  The facts are read from the AST.
2. **Compiled-from-YAML graph** — ``create_orchestrator_graph()`` delegates to
   ``dag_schema.compiler`` and the wiring lives in a pipeline YAML.  The
   extractor detects this (no ``add_node`` calls in the factory) and reads the
   facts from the referenced YAML instead, flagging ``compiled_from_yaml``.

The result is a :class:`WorkflowFacts` object: the ground truth the generated
YAML is compared against during review.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple, Union

PathLike = Union[str, Path]

#: Reserved terminal marker used by the schema.
END = "__end__"

#: Names that mean "end the graph" in LangGraph code.
_END_NAMES = frozenset({"END", "__end__", "end"})

#: Default pipeline path relative to the orchestrator package.
_DEFAULT_PIPELINE = Path("pipelines") / "orchestrator.yaml"


@dataclass(frozen=True)
class ConditionalFact:
    """A single conditional transition extracted from the workflow.

    ``routes`` maps a route key to a target node id (or ``__end__``).
    ``router`` is the name of the Python helper that produced the route key,
    when one could be identified.
    """

    source: str
    router: Optional[str] = None
    routes: Mapping[str, str] = field(default_factory=dict)
    default: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source": self.source,
            "router": self.router,
            "routes": dict(self.routes),
            "default": self.default,
        }


@dataclass(frozen=True)
class WorkflowFacts:
    """The workflow wiring extracted from the Python graph.

    Attributes
    ----------
    source_path:
        The file the facts were read from.
    factory:
        The factory function name (``create_orchestrator_graph``).
    nodes:
        Node ids in declaration order.
    edges:
        ``(source, target)`` pairs for unconditional edges.
    conditionals:
        :class:`ConditionalFact` entries for conditional transitions.
    entrypoint:
        The graph entrypoint node id, when declared.
    terminal_states:
        Terminal markers (always includes ``__end__``).
    routers:
        ``router name -> tuple of route keys it can return``.
    compiled_from_yaml:
        True when the factory delegates to the YAML compiler.
    pipeline_path:
        The pipeline YAML the graph is compiled from, when detected.
    notes:
        Human-readable observations for the conversion prompt.
    """

    source_path: str
    factory: str = "create_orchestrator_graph"
    nodes: Tuple[str, ...] = ()
    edges: Tuple[Tuple[str, str], ...] = ()
    conditionals: Tuple[ConditionalFact, ...] = ()
    entrypoint: Optional[str] = None
    terminal_states: Tuple[str, ...] = (END,)
    routers: Mapping[str, Tuple[str, ...]] = field(default_factory=dict)
    compiled_from_yaml: bool = False
    pipeline_path: Optional[str] = None
    notes: Tuple[str, ...] = ()

    # -- convenience -----------------------------------------------------
    def node_ids(self) -> Tuple[str, ...]:
        return self.nodes

    def edge_pairs(self) -> Tuple[Tuple[str, str], ...]:
        return self.edges

    def conditional_sources(self) -> Tuple[str, ...]:
        return tuple(c.source for c in self.conditionals)

    def conditional_for(self, source: str) -> Optional[ConditionalFact]:
        for conditional in self.conditionals:
            if conditional.source == source:
                return conditional
        return None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source_path": self.source_path,
            "factory": self.factory,
            "nodes": list(self.nodes),
            "edges": [list(e) for e in self.edges],
            "conditionals": [c.to_dict() for c in self.conditionals],
            "entrypoint": self.entrypoint,
            "terminal_states": list(self.terminal_states),
            "routers": {name: list(keys) for name, keys in self.routers.items()},
            "compiled_from_yaml": self.compiled_from_yaml,
            "pipeline_path": self.pipeline_path,
            "notes": list(self.notes),
        }


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def extract_workflow_facts(
    graph_path: PathLike = ".shared_orchestrator/graph.py",
    *,
    repo_root: Optional[PathLike] = None,
) -> WorkflowFacts:
    """Extract :class:`WorkflowFacts` from a Python graph module.

    ``graph_path`` may be absolute or relative to ``repo_root`` (defaults to
    the current working directory).  The module is parsed with :mod:`ast`; it
    is never imported or executed.
    """
    path = Path(graph_path)
    if not path.is_absolute() and repo_root is not None:
        path = Path(repo_root) / path
    path = path.resolve()
    try:
        source = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise FileNotFoundError(f"cannot read graph module {path}: {exc}") from exc
    return extract_workflow_facts_from_source(
        source,
        source_path=str(path),
        repo_root=repo_root,
    )


def extract_workflow_facts_from_source(
    source: str,
    *,
    source_path: str = "<string>",
    repo_root: Optional[PathLike] = None,
) -> WorkflowFacts:
    """Extract :class:`WorkflowFacts` from Python source text.

    This is the testable core of :func:`extract_workflow_facts`; it takes the
    module source directly so tests do not need a file on disk.
    """
    tree = _parse(source, source_path)
    return _extract_from_ast(tree, source_path=source_path, repo_root=repo_root)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------
def _parse(source: str, source_path: str) -> ast.Module:
    """Parse ``source`` into an AST, raising ``SyntaxError`` with context."""
    try:
        return ast.parse(source, filename=source_path)
    except SyntaxError as exc:  # pragma: no cover - defensive
        raise SyntaxError(f"cannot parse {source_path}: {exc.msg}") from exc


def _find_factory(tree: ast.Module, factory: str) -> Optional[ast.FunctionDef]:
    """Return the ``factory`` function definition, if present."""
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == factory:
            return node  # type: ignore[return-value]
    return None


def _call_name(node: ast.AST) -> Optional[str]:
    """Return the dotted name of a call target (``workflow.add_node`` -> ``add_node``)."""
    if not isinstance(node, ast.Call):
        return None
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def _literal(node: ast.AST) -> Any:
    """Return the literal value of ``node`` or ``None`` when it is not literal."""
    try:
        return ast.literal_eval(node)
    except (ValueError, SyntaxError):
        return None


def _target_name(node: ast.AST) -> Optional[str]:
    """Normalize a node-id argument to a string, mapping ``END`` to ``__end__``."""
    if isinstance(node, ast.Name) and node.id in _END_NAMES:
        return END
    if isinstance(node, ast.Attribute) and node.attr in _END_NAMES:
        return END
    value = _literal(node)
    if isinstance(value, str):
        return END if value in _END_NAMES else value
    return None


def _routes_from_dict_literal(node: Optional[ast.AST]) -> Dict[str, str]:
    """Recover ``route key -> target`` from a dict literal with non-literal values.

    ``{"approved": PLANNER_NODE, "blocked": END}`` yields
    ``{"approved": "", "blocked": "__end__"}``: keys are always recovered, and
    targets are recovered when the value is a literal or an ``END`` marker.
    """
    if not isinstance(node, ast.Dict):
        return {}
    routes: Dict[str, str] = {}
    for key_node, value_node in zip(node.keys, node.values):
        key = _literal(key_node) if key_node is not None else None
        if not isinstance(key, str):
            continue
        target = _target_name(value_node)
        routes[key] = target if target is not None else ""
    return routes


def _extract_routers(tree: ast.Module) -> Dict[str, Tuple[str, ...]]:
    """Return ``router name -> route keys`` for every ``should_continue_*`` helper.

    Route keys are the string literals the helper returns.  Helpers that do not
    return string literals (e.g. they delegate to a routing table) yield an
    empty tuple.
    """
    routers: Dict[str, Tuple[str, ...]] = {}
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not node.name.startswith("should_continue"):
            continue
        keys: List[str] = []
        for child in ast.walk(node):
            if isinstance(child, ast.Return) and child.value is not None:
                value = _literal(child.value)
                if isinstance(value, str) and value not in keys:
                    keys.append(value)
        routers[node.name] = tuple(keys)
    return routers


def _extract_from_ast(
    tree: ast.Module,
    *,
    source_path: str,
    repo_root: Optional[PathLike],
) -> WorkflowFacts:
    """Extract facts from a parsed module, handling both graph shapes."""
    factory = _find_factory(tree, "create_orchestrator_graph")
    routers = _extract_routers(tree)

    nodes: List[str] = []
    edges: List[Tuple[str, str]] = []
    conditionals: List[ConditionalFact] = []
    entrypoint: Optional[str] = None
    notes: List[str] = []

    if factory is not None:
        for call in ast.walk(factory):
            name = _call_name(call)
            if name is None:
                continue
            args = call.args  # type: ignore[attr-defined]
            if name == "add_node" and args:
                node_id = _target_name(args[0])
                if node_id and node_id not in nodes:
                    nodes.append(node_id)
            elif name == "add_edge" and len(args) >= 2:
                source = _target_name(args[0])
                target = _target_name(args[1])
                if source and target:
                    edges.append((source, target))
            elif name == "add_conditional_edges" and len(args) >= 2:
                source = _target_name(args[0])
                if not source:
                    continue
                router = None
                if isinstance(args[1], ast.Name):
                    router = args[1].id
                elif isinstance(args[1], ast.Attribute):
                    router = args[1].attr
                routes: Dict[str, str] = {}
                if len(args) >= 3:
                    # Recover route keys from the dict literal (always possible)
                    # and targets where they are literals or ``END`` markers.
                    routes = _routes_from_dict_literal(args[2])
                    if not routes:
                        # The path map is not a dict literal (e.g. a module-level
                        # constant).  Fall back to the route keys the router
                        # helper returns, mapping each to an unknown target.
                        for key in routers.get(router or "", ()):
                            routes.setdefault(key, "")
                conditionals.append(
                    ConditionalFact(source=source, router=router, routes=routes)
                )
            elif name == "set_entry_point" and args:
                entrypoint = _target_name(args[0])

    pipeline_path = _detect_pipeline_path(tree, repo_root)
    compiled_from_yaml = not nodes and _delegates_to_compiler(tree)

    if compiled_from_yaml and pipeline_path is not None:
        notes.append(
            "create_orchestrator_graph() delegates to the YAML compiler; facts "
            f"were read from {pipeline_path}."
        )
        return _facts_from_pipeline(
            pipeline_path,
            source_path=source_path,
            repo_root=repo_root,
            routers=routers,
            notes=tuple(notes),
        )

    if factory is None:
        notes.append(
            "no create_orchestrator_graph() factory found; the module may not "
            "define a LangGraph workflow."
        )

    return WorkflowFacts(
        source_path=source_path,
        nodes=tuple(nodes),
        edges=tuple(edges),
        conditionals=tuple(conditionals),
        entrypoint=entrypoint,
        terminal_states=(END,),
        routers=routers,
        compiled_from_yaml=False,
        pipeline_path=pipeline_path,
        notes=tuple(notes),
    )


def _delegates_to_compiler(tree: ast.Module) -> bool:
    """Return True when the module compiles its graph from a YAML DAG.

    Detected by the presence of the compiler entrypoints
    (``build_orchestrator_compiler`` / ``DagCompiler`` / ``compile_dag`` /
    ``compile_orchestrator_graph``) anywhere in the module.
    """
    markers = {
        "build_orchestrator_compiler",
        "DagCompiler",
        "compile_dag",
        "compile_orchestrator_graph",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in markers:
            return True
        if isinstance(node, ast.Attribute) and node.attr in markers:
            return True
    return False


def _detect_pipeline_path(
    tree: ast.Module, repo_root: Optional[PathLike]
) -> Optional[str]:
    """Return the pipeline YAML path referenced by the module, if any.

    Looks for a ``pipelines/<name>.yaml`` string literal (the canonical
    location) and resolves it against ``repo_root`` when supplied.  When the
    module compiles from YAML but does not spell out the path, the canonical
    ``pipelines/orchestrator.yaml`` is assumed.
    """
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            value = node.value.strip()
            if value.endswith(".yaml") and "pipelines" in value.replace("\\", "/"):
                if repo_root is not None and not Path(value).is_absolute():
                    return str((Path(repo_root) / value).resolve())
                return value
    if _delegates_to_compiler(tree) and repo_root is not None:
        candidate = Path(repo_root) / _DEFAULT_PIPELINE
        if candidate.exists():
            return str(candidate.resolve())
    return None


def _facts_from_pipeline(
    pipeline_path: PathLike,
    *,
    source_path: str,
    repo_root: Optional[PathLike],
    routers: Optional[Mapping[str, Tuple[str, ...]]] = None,
    notes: Tuple[str, ...] = (),
) -> WorkflowFacts:
    """Read :class:`WorkflowFacts` from a pipeline YAML document."""
    from ..conditions import default_predicate_registry
    from ..custom_nodes import orchestrator_custom_nodes
    from ..loader import load_dag

    dag = load_dag(
        pipeline_path,
        registry=default_predicate_registry(),
        custom_nodes=orchestrator_custom_nodes(),
        allow_cycles=True,
    )
    conditionals = tuple(
        ConditionalFact(
            source=transition.source,
            router=transition.condition,
            routes=dict(transition.routes),
            default=transition.default,
        )
        for transition in dag.conditionals
    )
    return WorkflowFacts(
        source_path=source_path,
        nodes=dag.node_ids(),
        edges=tuple((edge.source, edge.target) for edge in dag.edges),
        conditionals=conditionals,
        entrypoint=dag.entrypoint,
        terminal_states=tuple(dag.terminal_states) or (END,),
        routers=dict(routers or {}),
        compiled_from_yaml=True,
        pipeline_path=str(pipeline_path),
        notes=notes,
    )


__all__ = [
    "ConditionalFact",
    "WorkflowFacts",
    "extract_workflow_facts",
    "extract_workflow_facts_from_source",
]
