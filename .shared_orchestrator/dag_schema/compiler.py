"""Compile a normalized :class:`~dag_schema.types.Dag` into a LangGraph ``StateGraph``.

This is the bridge between the declarative YAML pipeline and the executable
LangGraph runtime.  It replaces hand-written ``add_node`` / ``add_edge`` /
``add_conditional_edges`` / ``set_entry_point`` calls with a single pass over
the parsed DAG:

* every :class:`~dag_schema.types.Node` becomes an ``add_node`` call whose
  callable is produced by the :class:`~dag_schema.contract.ExecutionContract`
  (so generic verbs and custom nodes share one execution path);
* every :class:`~dag_schema.types.Edge` becomes an ``add_edge`` call;
* every :class:`~dag_schema.types.ConditionalTransition` becomes an
  ``add_conditional_edges`` call whose router evaluates the condition (named
  predicate or expression) and maps the resulting route key to a target node;
* the DAG ``entrypoint`` becomes ``set_entry_point``.

Design rules
------------
1. **The compiler never invents behaviour.**  It only emits the four LangGraph
   verbs above; routing semantics live in :mod:`dag_schema.conditions` and node
   semantics live in :mod:`dag_schema.contract`.
2. **Checkpointer behaviour is preserved.**  ``checkpointer`` may be passed
   explicitly, or resolved from ``graph.checkpointer`` (``memory`` / ``none``)
   combined with the interactive flag — exactly mirroring the legacy
   ``create_orchestrator_graph()`` behaviour (``MemorySaver`` only when
   interactive).
3. **Interactive vs non-interactive is preserved.**  The interactive flag is
   threaded into the execution services (``interactive``) and into the
   ``human_review`` verb (``interrupt`` service), so a compiled graph behaves
   like the hand-wired one.
4. **Generic node context payloads are attachable.**  ``context_payloads`` maps
   a node id to extra :class:`~dag_schema.types.ContextInjection` entries that
   are appended to the node's declared ``context`` before execution.  This lets
   a caller inject ``soul.md`` / ``skills.md`` / free-form blocks without
   editing the YAML.
5. **Compilation is inspectable.**  :class:`CompiledGraph` records the emitted
   nodes, edges, conditional edges and entrypoint so tests can assert parity
   with the legacy wiring without invoking the graph.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from .conditions import (
    ConditionError,
    PredicateRegistry,
    default_predicate_registry,
    evaluate_condition,
)
from .contract import (
    ExecutionContract,
    NodeExecutionError,
    build_default_contract,
)
from .context import resolve_context
from .types import (
    END,
    ConditionalTransition,
    ContextInjection,
    Dag,
    Node,
    normalize_route_key,
)

PathLike = Union[str, Path]

#: Checkpointer modes understood by the compiler.
CHECKPOINTER_MODES: Tuple[str, ...] = ("memory", "none")

#: Service key used to pass the interactive flag to handlers.
INTERACTIVE_SERVICE = "interactive"


class CompilerError(ValueError):
    """Raised when a DAG cannot be compiled into a LangGraph ``StateGraph``."""


@dataclass(frozen=True)
class CompiledGraph:
    """The result of compiling a DAG.

    ``graph`` is the compiled LangGraph application (``StateGraph.compile()``
    output).  The remaining fields record exactly what the compiler emitted so
    callers and tests can inspect the wiring without running the graph.
    """

    graph: Any
    dag: Dag
    nodes: Tuple[str, ...] = ()
    edges: Tuple[Tuple[str, str], ...] = ()
    conditional_edges: Tuple[Tuple[str, str], ...] = ()
    entrypoint: Optional[str] = None
    checkpointer: Any = None
    interactive: bool = False
    context_payloads: Mapping[str, Tuple[ContextInjection, ...]] = field(default_factory=dict)

    def node_ids(self) -> Tuple[str, ...]:
        return self.nodes

    def edge_pairs(self) -> Tuple[Tuple[str, str], ...]:
        return self.edges

    def conditional_sources(self) -> Tuple[str, ...]:
        return tuple(source for source, _ in self.conditional_edges)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "nodes": list(self.nodes),
            "edges": [list(e) for e in self.edges],
            "conditional_edges": [list(c) for c in self.conditional_edges],
            "entrypoint": self.entrypoint,
            "interactive": self.interactive,
            "checkpointer": type(self.checkpointer).__name__ if self.checkpointer else None,
            "context_payloads": {
                node_id: [entry.to_dict() for entry in entries]
                for node_id, entries in self.context_payloads.items()
            },
        }


class DagCompiler:
    """Compiles a :class:`Dag` into a LangGraph ``StateGraph``.

    Parameters
    ----------
    dag:
        The normalized pipeline definition to compile.
    contract:
        The :class:`ExecutionContract` used to resolve nodes to handlers.  When
        omitted, :func:`build_default_contract` is used with ``services`` and
        ``repo_root``.
    services:
        Runtime services injected into every node handler (``memory``,
        ``store``, ``telemetry``, ``interrupt``, ...).  The ``interactive``
        flag is added automatically.
    repo_root:
        Base directory used to resolve ``file:`` context payloads.
    registry:
        Predicate registry for named conditions.  Defaults to
        :func:`default_predicate_registry`.
    interactive:
        Whether the graph runs with human-in-the-loop interrupts.  When
        ``None`` the DAG's ``graph.interactive`` flag is used.
    checkpointer:
        An explicit checkpointer instance.  When ``None`` it is resolved from
        ``graph.checkpointer`` and ``interactive`` (see
        :meth:`resolve_checkpointer`).
    context_payloads:
        Extra context injected per node id, appended to the node's declared
        ``context`` entries.
    state_schema:
        The LangGraph state schema.  Defaults to :class:`state.AgentState`.
    """

    def __init__(
        self,
        dag: Dag,
        *,
        contract: Optional[ExecutionContract] = None,
        services: Optional[Mapping[str, Any]] = None,
        repo_root: Optional[PathLike] = None,
        registry: Optional[PredicateRegistry] = None,
        interactive: Optional[bool] = None,
        checkpointer: Optional[Any] = None,
        context_payloads: Optional[Mapping[str, Sequence[ContextInjection]]] = None,
        state_schema: Optional[Any] = None,
    ) -> None:
        if not isinstance(dag, Dag):
            raise CompilerError(f"expected a Dag, got {type(dag).__name__}")
        self.dag = dag
        self.repo_root = Path(repo_root).resolve() if repo_root else None
        self.registry = registry or default_predicate_registry()
        self._interactive = bool(dag.graph.interactive if interactive is None else interactive)
        self._explicit_checkpointer = checkpointer
        self._state_schema = state_schema
        self._context_payloads: Dict[str, Tuple[ContextInjection, ...]] = _normalize_payloads(
            context_payloads
        )

        base_services: Dict[str, Any] = dict(services or {})
        base_services[INTERACTIVE_SERVICE] = self._interactive
        self.services = base_services

        if contract is None:
            contract = build_default_contract(
                services=base_services,
                repo_root=self.repo_root,
            )
        else:
            for name, value in base_services.items():
                contract.register_service(name, value)
        self.contract = contract

    # -- configuration ---------------------------------------------------
    @property
    def interactive(self) -> bool:
        """Whether the compiled graph runs interactively."""
        return self._interactive

    def resolve_checkpointer(self) -> Any:
        """Resolve the checkpointer instance for this compilation.

        Precedence:

        1. an explicit ``checkpointer`` passed to the compiler;
        2. ``graph.checkpointer == "none"`` -> ``None``;
        3. ``graph.checkpointer == "memory"`` -> ``MemorySaver()`` when the
           graph is interactive, otherwise ``None``.

        This mirrors the legacy ``create_orchestrator_graph()`` behaviour where
        a ``MemorySaver`` is only attached in interactive mode.
        """
        if self._explicit_checkpointer is not None:
            return self._explicit_checkpointer
        mode = str(self.dag.graph.checkpointer or "memory").strip().lower()
        if mode not in CHECKPOINTER_MODES:
            raise CompilerError(
                f"unsupported checkpointer mode {mode!r}; supported: {list(CHECKPOINTER_MODES)}"
            )
        if mode == "none":
            return None
        if not self._interactive:
            return None
        from langgraph.checkpoint.memory import MemorySaver

        return MemorySaver()

    def resolve_state_schema(self) -> Any:
        """Return the LangGraph state schema class."""
        if self._state_schema is not None:
            return self._state_schema
        name = str(self.dag.graph.state_schema or "AgentState").strip()
        if name != "AgentState":
            raise CompilerError(
                f"unsupported state schema {name!r}; only 'AgentState' is available"
            )
        from state import AgentState

        return AgentState

    def node_context(self, node: Node) -> Tuple[ContextInjection, ...]:
        """Return the effective context entries for ``node``.

        Declared ``node.context`` entries come first, followed by any
        ``context_payloads`` registered for the node id.
        """
        declared = tuple(node.context or ())
        extra = self._context_payloads.get(node.id, ())
        return declared + extra

    # -- emission --------------------------------------------------------
    def build_node_function(self, node: Node) -> Callable[[Mapping[str, Any]], Dict[str, Any]]:
        """Return a LangGraph-compatible ``state -> update`` callable for ``node``.

        The callable resolves the node's effective context (declared entries
        plus any attached ``context_payloads``) and delegates to the execution
        contract, so generic verbs and custom nodes share one path.
        """
        context_entries = self.node_context(node)
        # Execute against a node whose context is the merged set (declared +
        # attached payloads) so the contract resolves the full bundle and the
        # handler's ``invocation.context`` includes the generic payloads.
        effective_node = (
            node
            if context_entries == tuple(node.context or ())
            else replace(node, context=context_entries)
        )

        def _node_fn(state: Mapping[str, Any]) -> Dict[str, Any]:
            # Resolve context eagerly so a missing required payload fails with
            # an actionable error before the handler runs.  The resolved bundle
            # is attached to the invocation services as ``node_context`` so
            # handlers can consume generic payloads (soul.md, skills.md, ...).
            # ``context_blobs`` (a service) supplies any ``blob:`` payloads.
            node_context = resolve_context(
                context_entries,
                state,
                repo_root=self.repo_root,
                blobs=self.services.get("context_blobs"),
            )
            services = dict(self.services)
            services["node_context"] = node_context

            # Observability: wrap every node/agent execution in an OTel span so
            # it gets a span_id and span timing.  ``start_span`` is a no-op when
            # tracing is disabled, so this is safe in offline/test runs.
            thread_id = state.get("thread_id") if isinstance(state, Mapping) else None
            conversation_id = state.get("conversation_id") if isinstance(state, Mapping) else None
            span_attrs: Dict[str, Any] = {
                "agent.name": node.id,
                "agent.kind": node.kind,
                "agent.verb": node.verb or "",
                "agent.thread_id": thread_id,
                "agent.conversation_id": conversation_id,
            }
            try:
                from observability import current_span_id, start_span
            except Exception:  # noqa: BLE001
                start_span = None  # type: ignore[assignment]
                current_span_id = None  # type: ignore[assignment]

            if start_span is not None:
                span_ctx = start_span(f"agent.{node.id}", attributes=span_attrs)
            else:
                import contextlib as _contextlib

                span_ctx = _contextlib.nullcontext(None)

            with span_ctx as span:
                if span is not None and current_span_id is not None:
                    span_id = current_span_id()
                    if span_id:
                        services["span_id"] = span_id
                try:
                    result = self.contract.execute(effective_node, state, services=services)
                except NodeExecutionError as exc:
                    # LangGraph control-flow exceptions (interrupts, graph
                    # bubbles) must propagate untouched so the runtime can pause
                    # and resume the graph; the contract wraps them in
                    # NodeExecutionError, so unwrap and re-raise the original.
                    cause = exc.__cause__
                    if cause is not None and _is_graph_bubble_up(cause):
                        raise cause
                    raise
                update = dict(result.update)
                if result.logs:
                    existing = list(state.get("logs") or [])
                    update["logs"] = existing + list(result.logs)
                # Propagate the span_id into state so downstream logs can
                # correlate with this agent's span.
                if span is not None and current_span_id is not None:
                    span_id = current_span_id()
                    if span_id:
                        update.setdefault("span_id", span_id)
                return update

        _node_fn.__name__ = f"node_{node.id}"
        _node_fn.__doc__ = f"Compiled node {node.id!r} ({node.kind})."
        return _node_fn

    def build_router(
        self, transition: ConditionalTransition
    ) -> Callable[[Mapping[str, Any]], str]:
        """Return a LangGraph router callable for ``transition``.

        The router evaluates the transition's condition against the state and
        returns the *route key* that LangGraph resolves through the path map
        produced by :meth:`route_map`.  An unknown route key falls back to the
        transition's ``default`` (exposed as the ``__default__`` path-map key)
        and finally to ``END``.
        """
        condition = transition.condition
        routes = dict(transition.routes)
        default = transition.default
        registry = self.registry
        source = transition.source

        def _router(state: Mapping[str, Any]) -> str:
            try:
                route_key = evaluate_condition(condition, state, registry)
            except ConditionError as exc:
                raise CompilerError(
                    f"conditional transition from {source!r} failed: {exc}"
                ) from exc
            normalized = normalize_route_key(route_key)
            if normalized in routes:
                return normalized
            if default is not None:
                return "__default__"
            return END

        _router.__name__ = f"router_{source}"
        return _router

    def route_map(self, transition: ConditionalTransition) -> Dict[str, Any]:
        """Return the ``route key -> target`` mapping for ``transition``.

        The mapping is what LangGraph uses to translate a router's return value
        into the next node.  ``END`` is included as a valid target.
        """
        mapping: Dict[str, Any] = {}
        for key, target in transition.routes.items():
            mapping[normalize_route_key(key)] = target
        if transition.default is not None:
            mapping.setdefault("__default__", transition.default)
        # The router may return END when no route matches and there is no
        # default; make sure LangGraph can resolve that key.
        mapping.setdefault(END, END)
        return mapping

    def compile(self) -> CompiledGraph:
        """Compile the DAG and return a :class:`CompiledGraph`."""
        from langgraph.graph import END as LG_END
        from langgraph.graph import StateGraph

        dag = self.dag
        state_schema = self.resolve_state_schema()
        workflow = StateGraph(state_schema)

        # 1. add_node for every declared node.
        node_ids: List[str] = []
        for node in dag.nodes:
            workflow.add_node(node.id, self.build_node_function(node))
            node_ids.append(node.id)

        # 2. set_entry_point.
        if dag.entrypoint not in node_ids:
            raise CompilerError(
                f"entrypoint {dag.entrypoint!r} is not a declared node; "
                f"declared nodes: {node_ids}"
            )
        workflow.set_entry_point(dag.entrypoint)

        # 3. add_edge for every unconditional edge.
        edge_pairs: List[Tuple[str, str]] = []
        for edge in dag.edges:
            target = LG_END if edge.target == END else edge.target
            workflow.add_edge(edge.source, target)
            edge_pairs.append((edge.source, edge.target))

        # 4. add_conditional_edges for every conditional transition.
        conditional_pairs: List[Tuple[str, str]] = []
        for transition in dag.conditionals:
            router = self.build_router(transition)
            mapping = {
                key: (LG_END if target == END else target)
                for key, target in self.route_map(transition).items()
            }
            workflow.add_conditional_edges(transition.source, router, mapping)
            conditional_pairs.append((transition.source, transition.condition))

        checkpointer = self.resolve_checkpointer()
        compiled = workflow.compile(checkpointer=checkpointer)

        return CompiledGraph(
            graph=compiled,
            dag=dag,
            nodes=tuple(node_ids),
            edges=tuple(edge_pairs),
            conditional_edges=tuple(conditional_pairs),
            entrypoint=dag.entrypoint,
            checkpointer=checkpointer,
            interactive=self._interactive,
            context_payloads=dict(self._context_payloads),
        )


# ---------------------------------------------------------------------------
# Convenience entrypoints
# ---------------------------------------------------------------------------
def compile_dag(
    dag: Dag,
    *,
    contract: Optional[ExecutionContract] = None,
    services: Optional[Mapping[str, Any]] = None,
    repo_root: Optional[PathLike] = None,
    registry: Optional[PredicateRegistry] = None,
    interactive: Optional[bool] = None,
    checkpointer: Optional[Any] = None,
    context_payloads: Optional[Mapping[str, Sequence[ContextInjection]]] = None,
    state_schema: Optional[Any] = None,
) -> CompiledGraph:
    """Compile ``dag`` into a :class:`CompiledGraph`."""
    compiler = DagCompiler(
        dag,
        contract=contract,
        services=services,
        repo_root=repo_root,
        registry=registry,
        interactive=interactive,
        checkpointer=checkpointer,
        context_payloads=context_payloads,
        state_schema=state_schema,
    )
    return compiler.compile()


def compile_orchestrator_graph(
    *,
    dag: Optional[Dag] = None,
    dag_path: Optional[PathLike] = None,
    repo_root: Optional[PathLike] = None,
    services: Optional[Mapping[str, Any]] = None,
    contract: Optional[ExecutionContract] = None,
    registry: Optional[PredicateRegistry] = None,
    interactive: bool = False,
    checkpointer: Optional[Any] = None,
    context_payloads: Optional[Mapping[str, Sequence[ContextInjection]]] = None,
    state_schema: Optional[Any] = None,
) -> CompiledGraph:
    """Load (if needed) and compile the orchestrator pipeline DAG.

    ``dag`` takes precedence over ``dag_path``.  When neither is supplied the
    canonical pipeline at ``<repo_root>/pipelines/orchestrator.yaml`` is loaded.
    """
    if dag is None:
        dag = _load_orchestrator_dag(dag_path=dag_path, repo_root=repo_root, registry=registry)
    return compile_dag(
        dag,
        contract=contract,
        services=services,
        repo_root=repo_root,
        registry=registry,
        interactive=interactive,
        checkpointer=checkpointer,
        context_payloads=context_payloads,
        state_schema=state_schema,
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _is_graph_bubble_up(exc: BaseException) -> bool:
    """Return True when ``exc`` is a LangGraph control-flow exception.

    LangGraph raises ``GraphBubbleUp`` subclasses (notably ``GraphInterrupt``)
    to pause/resume a graph.  These must never be swallowed by node error
    handling, so the compiler re-raises them untouched.
    """
    try:
        from langgraph.errors import GraphBubbleUp
    except Exception:  # pragma: no cover - langgraph always present at runtime
        return False
    return isinstance(exc, GraphBubbleUp)


def _normalize_payloads(
    payloads: Optional[Mapping[str, Sequence[ContextInjection]]],
) -> Dict[str, Tuple[ContextInjection, ...]]:
    """Validate and normalize a ``node id -> context entries`` mapping."""
    if not payloads:
        return {}
    normalized: Dict[str, Tuple[ContextInjection, ...]] = {}
    for node_id, entries in payloads.items():
        if isinstance(entries, ContextInjection):
            entries = (entries,)
        items: List[ContextInjection] = []
        for entry in entries or ():
            if not isinstance(entry, ContextInjection):
                raise CompilerError(
                    f"context payload for node {node_id!r} must be ContextInjection "
                    f"entries, got {type(entry).__name__}"
                )
            items.append(entry)
        normalized[str(node_id)] = tuple(items)
    return normalized


def _default_pipeline_path(repo_root: Optional[PathLike]) -> Path:
    """Return the canonical orchestrator pipeline path for ``repo_root``."""
    if repo_root is not None:
        return Path(repo_root).resolve() / "pipelines" / "orchestrator.yaml"
    # dag_schema/compiler.py -> dag_schema -> .shared_orchestrator -> repo root
    return Path(__file__).resolve().parent.parent.parent / "pipelines" / "orchestrator.yaml"


def _load_orchestrator_dag(
    *,
    dag_path: Optional[PathLike],
    repo_root: Optional[PathLike],
    registry: Optional[PredicateRegistry],
) -> Dag:
    """Load the orchestrator pipeline DAG from disk."""
    from .custom_nodes import orchestrator_custom_nodes
    from .loader import load_dag

    path = Path(dag_path) if dag_path is not None else _default_pipeline_path(repo_root)
    return load_dag(
        path,
        registry=registry or default_predicate_registry(),
        custom_nodes=orchestrator_custom_nodes(),
        allow_cycles=True,
    )


__all__ = [
    "CHECKPOINTER_MODES",
    "INTERACTIVE_SERVICE",
    "CompiledGraph",
    "CompilerError",
    "DagCompiler",
    "compile_dag",
    "compile_orchestrator_graph",
]
