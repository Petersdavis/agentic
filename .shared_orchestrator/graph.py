"""Production LangGraph StateGraph implementation for agentic orchestrator."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, Optional

# Ensure package directory is on sys.path for direct module imports
pkg_dir = str(Path(__file__).resolve().parent)
if pkg_dir not in sys.path:
    sys.path.insert(0, pkg_dir)

from langgraph.graph import END

from circuit_breaker import write_circuit_breaker_issue
from dag_schema import Dag, DagCompiler
from groomer import KNOWN_CREDENTIAL_MAP, groomer_node_exec, human_review_node_exec
from memory import MemoryEmbedder, MemorySubsystem
from memory_agent import MinimalContextMemoryAgent, memory_agent_node_exec
from nodes.planner import planner_node_exec
from nodes.reviewer import reviewer_node_exec
from nodes.worker import code_writer_node_exec, execute_worker_tool
from plan_manager import (
    DEFAULT_PLAN_ID,
    apply_proposed_plan,
    get_task_by_id,
    read_task_spec,
    update_task_progress,
    update_task_scratch_notes,
    update_task_status,
)
from plan_store import PlanStore, derive_plan_id
from state import AgentState
from store import OrchestratorStore, bootstrap_store
from telemetry import get_telemetry, init_telemetry
from workspace import EphemeralWorkspace, WorkspaceManager


class OrchestratorEngine:
    """Encapsulates node execution logic for the LangGraph StateGraph."""

    def __init__(
        self,
        repo_root: Optional[str | Path] = None,
        plan_id: Optional[str] = None,
        workspace_manager: Optional[WorkspaceManager] = None,
        validation_runner: Optional[Any] = None,
        interactive: bool = False,
        db_path: Optional[str | Path] = None,
        store: Optional[OrchestratorStore] = None,
        memory_subsystem: Optional[MemorySubsystem] = None,
        memory_agent: Optional[MinimalContextMemoryAgent] = None,
        embedder: Optional[MemoryEmbedder] = None,
        skills_dir: Optional[str | Path] = None,
        **kwargs: Any,
    ) -> None:
        self.repo_root = Path(repo_root).resolve() if repo_root else Path(__file__).resolve().parent.parent
        self.plan_id = derive_plan_id(plan_id or self.repo_root.name)
        self.workspace_manager = workspace_manager or WorkspaceManager(repo_root=self.repo_root)
        self.validation_runner = validation_runner
        self.interactive = interactive
        self.skills_dir = Path(skills_dir).resolve() if skills_dir is not None else None
        self.plan_dir = (self.repo_root / "plan").resolve()
        logs_dir = (self.plan_dir / "logs").resolve()
        existing_tel = get_telemetry()
        if existing_tel is not None and existing_tel.logs_dir == logs_dir:
            self.telemetry = existing_tel
        else:
            self.telemetry = init_telemetry(logs_dir)
        self.store = store or bootstrap_store(
            db_path=db_path,
            repo_root=self.repo_root,
        )
        self.plan_store = PlanStore(store=self.store)
        self.memory = memory_subsystem or MemorySubsystem(
            store=self.store,
            embedder=embedder,
        )
        self.memory_agent = memory_agent or MinimalContextMemoryAgent(self.memory)

    def _write_issue_report(self, *args: Any, **kwargs: Any) -> None:
        write_circuit_breaker_issue(*args, **kwargs)

    def _apply_proposed_plan(self, proposed_plan: Dict[str, Any]) -> None:
        apply_proposed_plan(self.plan_id, proposed_plan, store=self.store)

    def _execute_worker_tool(
        self,
        tool_name: str,
        tool_args: Dict[str, Any],
        tool_map: Dict[str, Any],
        ws: EphemeralWorkspace,
        effective_project_dir: Optional[Path] = None,
    ) -> str:
        return execute_worker_tool(
            tool_name=tool_name,
            tool_args=tool_args,
            tool_map=tool_map,
            ws=ws,
            repo_root=self.repo_root,
            workspace_manager=self.workspace_manager,
            effective_project_dir=effective_project_dir,
        )

    def groomer_node(self, state: AgentState) -> Dict[str, Any]:
        return groomer_node_exec(state, self.plan_id, self.telemetry, store=self.store)

    def human_review_node(self, state: AgentState) -> Dict[str, Any]:
        return human_review_node_exec(state, self.interactive)

    def planner_node(self, state: AgentState) -> Dict[str, Any]:
        return planner_node_exec(
            state,
            self.plan_id,
            self.workspace_manager,
            self.telemetry,
            memory_subsystem=self.memory,
            store=self.store,
            skills_dir=self.skills_dir,
        )

    def code_writer_node(self, state: AgentState) -> Dict[str, Any]:
        return code_writer_node_exec(
            state, self.repo_root, self.plan_id, self.workspace_manager, self.validation_runner, self.telemetry, store=self.store
        )

    def memory_agent_node(self, state: AgentState) -> Dict[str, Any]:
        return memory_agent_node_exec(
            state, self.repo_root, self.memory_agent, self.telemetry
        )

    def reviewer_node(self, state: AgentState) -> Dict[str, Any]:
        return reviewer_node_exec(
            state, self.repo_root, self.plan_id, self.workspace_manager, self.validation_runner, self.telemetry, store=self.store
        )

    # -- DAG compiler integration ---------------------------------------
    def node_handlers(self) -> Dict[str, Any]:
        """Return the custom-node handlers keyed by their YAML ``custom`` name.

        These are the special-purpose nodes that cannot be expressed as a
        generic verb (see :mod:`dag_schema.custom_nodes`).  The compiler binds
        them to the ``custom:`` references in the pipeline YAML.

        Each handler is adapted to the uniform ``handler(NodeInvocation) ->
        NodeResult`` contract by delegating to the engine's ``*_node`` methods
        with the invocation's state.
        """
        return {
            "groomer": _state_handler(self.groomer_node),
            "planner": _state_handler(self.planner_node),
            "memory_agent": _state_handler(self.memory_agent_node),
        }

    def compiler_services(self) -> Dict[str, Any]:
        """Return the runtime services injected into every compiled node.

        Generic verbs (``human_review``, ``workspace_edit``, ``review``) are
        adapted onto the engine's existing node implementations so the compiled
        graph preserves the exact runtime behaviour of the hand-wired graph.
        """
        services: Dict[str, Any] = {
            "interactive": self.interactive,
            "workspace": _WorkspaceEditAdapter(self),
            "reviewer": _ReviewAdapter(self),
            "memory": self.memory,
            "memory_agent": self.memory_agent,
            "store": self.store,
            "telemetry": self.telemetry,
            "plan_store": self.plan_store,
            "workspace_manager": self.workspace_manager,
            "validation_runner": self.validation_runner,
            "skills_dir": self.skills_dir,
        }
        # Only wire the human-in-the-loop interrupt in interactive mode; the
        # ``human_review`` verb auto-approves when no interrupt is injected,
        # which preserves the legacy non-interactive behaviour.
        if self.interactive:
            services["interrupt"] = self._interrupt
        return services

    def context_payloads(self) -> Dict[str, tuple]:
        """Return generic node context payloads attached by the compiler.

        The pipeline YAML already declares each node's role prompts and state
        slices.  This hook lets the engine attach *additional* generic payloads
        (``soul.md``, ``skills.md``, free-form blocks, ...) without editing the
        YAML.  It is empty by default so the compiled graph matches the legacy
        wiring exactly; callers may extend it via ``context_payloads=``.
        """
        return {}

    def _interrupt(self, payload: Any) -> Any:
        """Human-in-the-loop interrupt used by the ``human_review`` verb."""
        from langgraph.types import interrupt

        return interrupt(payload)


def _state_handler(fn: Any) -> Any:
    """Adapt an engine ``state -> update`` method to ``handler(NodeInvocation)``.

    The engine's node methods take the raw state mapping; the execution
    contract calls handlers with a :class:`~dag_schema.contract.NodeInvocation`.
    This wrapper bridges the two so custom nodes share the uniform contract.
    """
    from dag_schema import NodeResult

    def _handler(invocation: Any) -> Any:
        update = fn(dict(invocation.state))
        return NodeResult(update=dict(update or {}))

    _handler.__name__ = getattr(fn, "__name__", "state_handler")
    return _handler


class _WorkspaceEditAdapter:
    """Adapts the ``workspace_edit`` verb onto ``OrchestratorEngine.code_writer_node``.

    The generic ``workspace_edit`` handler calls ``workspace.edit(invocation)``
    and ``workspace.diff(invocation)``.  This adapter routes those calls to the
    engine's existing code-writer implementation so the compiled graph keeps the
    exact worker behaviour (tool loop, validation, diff capture).
    """

    def __init__(self, engine: OrchestratorEngine) -> None:
        self._engine = engine

    def edit(self, invocation: Any) -> str:
        update = self._engine.code_writer_node(dict(invocation.state))
        self._last_update = update
        return str(update.get("validation_output", ""))

    def diff(self, invocation: Any) -> str:
        update = getattr(self, "_last_update", None)
        if update is None:
            update = self._engine.code_writer_node(dict(invocation.state))
            self._last_update = update
        return str(update.get("diff", ""))


class _ReviewAdapter:
    """Adapts the ``review`` verb onto ``OrchestratorEngine.reviewer_node``."""

    def __init__(self, engine: OrchestratorEngine) -> None:
        self._engine = engine

    def __call__(self, invocation: Any) -> Dict[str, Any]:
        return self._engine.reviewer_node(dict(invocation.state))


# ---------------------------------------------------------------------------
# Legacy routing shims
#
# Routing is now declarative: the canonical rules live in
# ``pipelines/orchestrator.yaml`` (``conditionals:``) and are evaluated by the
# named predicates in :func:`dag_schema.default_predicate_registry`.  The
# functions below are kept only as thin, backward-compatible adapters for
# callers that still import them; they delegate to the same predicates the
# compiler uses, so there is a single source of truth for routing behaviour.
# ---------------------------------------------------------------------------
def _resolve_legacy_route(source: str, state: AgentState) -> str:
    """Resolve the declarative routing rule for ``source`` against ``state``.

    Loads the canonical pipeline DAG, builds its :class:`RoutingTable`, and
    resolves the rule for ``source`` using the default predicate registry.
    """
    from dag_schema import build_routing_table, default_predicate_registry
    from dag_schema.loader import load_dag

    dag = load_dag(
        _default_pipeline_path(None),
        registry=default_predicate_registry(),
        allow_cycles=True,
    )
    table = build_routing_table(dag)
    return table.resolve(source, dict(state), registry=default_predicate_registry())


def should_continue_reviewer(state: AgentState) -> str:
    """Evaluate routing after reviewer node (delegates to ``review_outcome``)."""
    return _resolve_legacy_route("reviewer", state)


def should_continue_planner(state: AgentState) -> str:
    """Evaluate routing after planner node (delegates to ``plan_exhausted``)."""
    return _resolve_legacy_route("planner", state)


def should_continue_groomer_review(state: AgentState) -> str:
    """Evaluate routing after human review (delegates to ``groomer_approved``)."""
    return _resolve_legacy_route("human_review", state)


def _default_pipeline_path(repo_root: Optional[str | Path]) -> Path:
    """Return the canonical orchestrator pipeline YAML path.

    Prefers ``<repo_root>/pipelines/orchestrator.yaml`` when it exists (so a
    project can ship its own pipeline), otherwise falls back to the pipeline
    bundled with the orchestrator package.
    """
    if repo_root is not None:
        candidate = Path(repo_root).resolve() / "pipelines" / "orchestrator.yaml"
        if candidate.exists():
            return candidate
    return Path(__file__).resolve().parent.parent / "pipelines" / "orchestrator.yaml"


def build_orchestrator_compiler(
    repo_root: Optional[str | Path] = None,
    plan_id: Optional[str] = None,
    workspace_manager: Optional[WorkspaceManager] = None,
    validation_runner: Optional[Any] = None,
    interactive: bool = False,
    checkpointer: Optional[Any] = None,
    dag: Optional[Dag] = None,
    dag_path: Optional[str | Path] = None,
    context_payloads: Optional[Dict[str, Any]] = None,
    **kwargs: Any,
) -> DagCompiler:
    """Build a :class:`DagCompiler` wired to an :class:`OrchestratorEngine`.

    The compiler reads the parsed pipeline DAG (``pipelines/orchestrator.yaml``
    by default) and emits ``add_node`` / ``add_edge`` / ``add_conditional_edges``
    / ``set_entry_point`` calls.  Custom nodes are bound to the engine's node
    implementations and generic verbs are adapted onto the same engine methods,
    so the compiled graph preserves the legacy runtime behaviour.
    """
    engine = OrchestratorEngine(
        repo_root=repo_root,
        plan_id=plan_id,
        workspace_manager=workspace_manager,
        validation_runner=validation_runner,
        interactive=interactive,
        **kwargs,
    )

    if dag is None:
        from dag_schema import default_predicate_registry
        from dag_schema.custom_nodes import orchestrator_custom_nodes
        from dag_schema.loader import load_dag

        path = Path(dag_path) if dag_path is not None else _default_pipeline_path(engine.repo_root)
        dag = load_dag(
            path,
            registry=default_predicate_registry(),
            custom_nodes=orchestrator_custom_nodes(),
            allow_cycles=True,
        )

    from dag_schema import build_default_contract

    # Context payloads are resolved relative to the orchestrator package (where
    # the role prompts live), not the target project's repo root.
    context_root = Path(__file__).resolve().parent.parent

    services = engine.compiler_services()
    contract = build_default_contract(services=services, repo_root=context_root)
    for name, handler in engine.node_handlers().items():
        contract.register_custom_handler(name, handler)

    payloads = dict(engine.context_payloads())
    if context_payloads:
        payloads.update(context_payloads)

    return DagCompiler(
        dag,
        contract=contract,
        services=services,
        repo_root=context_root,
        interactive=interactive,
        checkpointer=checkpointer,
        context_payloads=payloads,
        state_schema=AgentState,
    )


def create_orchestrator_graph(
    repo_root: Optional[str | Path] = None,
    plan_id: Optional[str] = None,
    workspace_manager: Optional[WorkspaceManager] = None,
    validation_runner: Optional[Any] = None,
    interactive: bool = False,
    checkpointer: Optional[Any] = None,
    dag: Optional[Dag] = None,
    dag_path: Optional[str | Path] = None,
    context_payloads: Optional[Dict[str, Any]] = None,
    **kwargs: Any,
):
    """Factory creating a compiled LangGraph StateGraph workflow.

    The graph is compiled from the declarative pipeline DAG by
    :class:`dag_schema.compiler.DagCompiler`; there are no direct node/edge
    declarations here.  Checkpointer behaviour is preserved: an explicit
    ``checkpointer`` wins, otherwise a ``MemorySaver`` is attached only in
    interactive mode.
    """
    compiler = build_orchestrator_compiler(
        repo_root=repo_root,
        plan_id=plan_id,
        workspace_manager=workspace_manager,
        validation_runner=validation_runner,
        interactive=interactive,
        checkpointer=checkpointer,
        dag=dag,
        dag_path=dag_path,
        context_payloads=context_payloads,
        **kwargs,
    )
    return compiler.compile().graph


# Default singleton instance for direct CLI / script imports
app = create_orchestrator_graph()
