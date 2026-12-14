"""Production LangGraph StateGraph implementation for agentic orchestrator.

The graph is compiled from the declarative pipeline at
``pipelines/orchestrator.yaml`` by :class:`dag_schema.compiler.DagCompiler`.
There are no hand-written ``add_node`` / ``add_edge`` / ``add_conditional_edges``
calls here.

Node design
-----------
Only two nodes are custom implementations (see
:mod:`dag_schema.custom_nodes`):

``groomer``
    Multi-turn backlog grooming / plan mutation.
``planner``
    Atomic task selection + dependency repair + worktree provisioning.

Every other node is a generic verb whose behaviour is configured entirely by
its YAML ``context:`` payloads and ``args:``:

``human_review``  -> ``human_review`` verb
``code_writer``   -> ``workspace_edit`` verb
``memory_agent``  -> ``llm_prompt`` verb
``reviewer``      -> ``review`` verb

The engine below only supplies the *services* those verbs call (LLM, workspace,
reviewer, memory, store, telemetry, ...).  It contains no per-node prompt
building and no per-node routing helpers.

Compatibility
-------------
:mod:`dag_schema.fallback` provides the single remaining piece of migration
scaffolding: an opt-in (``AGENTIC_DAG_FALLBACK=1``) path that loads the
pipeline bundled with the orchestrator package when a project's
``pipelines/orchestrator.yaml`` is missing.  It is temporary and is removed
once the YAML pipeline is stable for every project.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, Optional

# Ensure package directory is on sys.path for direct module imports
pkg_dir = str(Path(__file__).resolve().parent)
if pkg_dir not in sys.path:
    sys.path.insert(0, pkg_dir)

from circuit_breaker import write_circuit_breaker_issue
from dag_schema import Dag, DagCompiler
from dag_schema.fallback import resolve_pipeline_path
from groomer import groomer_node_exec
from memory import MemoryEmbedder, MemorySubsystem
from memory_agent import MinimalContextMemoryAgent
from nodes.planner import planner_node_exec
from nodes.reviewer import reviewer_node_exec
from nodes.worker import code_writer_node_exec, execute_worker_tool
from plan_manager import apply_proposed_plan
from plan_store import PlanStore, derive_plan_id
from state import AgentState
from store import OrchestratorStore, bootstrap_store
from telemetry import get_telemetry, init_telemetry
from workspace import EphemeralWorkspace, WorkspaceManager


class OrchestratorEngine:
    """Supplies the runtime services consumed by the generic verbs.

    The engine owns the long-lived collaborators (plan store, memory subsystem,
    workspace manager, telemetry) and adapts them to the small service
    interfaces documented in :mod:`dag_schema.handlers`.  It deliberately does
    *not* implement node behaviour: that lives in the verb handlers and in the
    two custom nodes.
    """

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

    # -- helpers kept for direct callers / tests -------------------------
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

    # -- custom node implementations -------------------------------------
    def groomer_node(self, state: AgentState) -> Dict[str, Any]:
        return groomer_node_exec(state, self.plan_id, self.telemetry, store=self.store)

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

    # -- generic verb services -------------------------------------------
    def code_writer_node(
        self,
        state: AgentState,
        prompt: Optional[str] = None,
        system_prompt: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Run the coder agent in the task worktree (``workspace_edit`` service)."""
        return code_writer_node_exec(
            state,
            self.repo_root,
            self.plan_id,
            self.workspace_manager,
            self.validation_runner,
            self.telemetry,
            store=self.store,
            prompt=prompt,
            system_prompt=system_prompt,
        )

    def reviewer_node(
        self,
        state: AgentState,
        prompt: Optional[str] = None,
        system_prompt: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Review the diff and merge/reject (``review`` service)."""
        return reviewer_node_exec(
            state,
            self.repo_root,
            self.plan_id,
            self.workspace_manager,
            self.validation_runner,
            self.telemetry,
            store=self.store,
            prompt=prompt,
            system_prompt=system_prompt,
        )

    # -- DAG compiler integration ---------------------------------------
    def node_handlers(self) -> Dict[str, Any]:
        """Return the custom-node handlers keyed by their YAML ``custom`` name.

        Only the two genuinely special-purpose nodes remain custom (see
        :mod:`dag_schema.custom_nodes`).  Each handler is adapted to the uniform
        ``handler(NodeInvocation) -> NodeResult`` contract.
        """
        return {
            "groomer": _state_handler(self.groomer_node),
            "planner": _state_handler(self.planner_node),
        }

    def compiler_services(self) -> Dict[str, Any]:
        """Return the runtime services injected into every compiled node.

        Generic verbs call these services; the engine never builds prompts or
        routes itself.
        """
        services: Dict[str, Any] = {
            "interactive": self.interactive,
            "workspace": _WorkspaceEditService(self),
            "reviewer": _ReviewService(self),
            "llm": _llm_service,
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

    def _interrupt(self, payload: Any) -> Any:
        """Human-in-the-loop interrupt used by the ``human_review`` verb."""
        from langgraph.types import interrupt

        return interrupt(payload)


def _llm_service(messages: Any, role: Optional[str] = None, args: Optional[Dict[str, Any]] = None) -> str:
    """``llm`` service backing the generic ``llm_prompt`` verb.

    Resolves the model for ``role`` through :func:`models.get_model_for_role`
    and invokes it with the rendered messages.  When no API key is configured
    for the role (offline / tests) it returns an empty string so the verb
    degrades gracefully instead of raising.
    """
    from config import config
    from models import get_model_for_role

    role_name = str(role or "memory")
    if not config.validate_keys([role_name]).get(role_name, False):
        return ""
    options = dict(args or {})
    temperature = float(options.get("temperature", 0.0) or 0.0)
    model = get_model_for_role(role_name, temperature=temperature)

    # Observability: each LLM request gets its own span with token usage and
    # model name attached.
    try:
        from observability import record_token_usage, resolve_model_name, start_span
    except Exception:  # noqa: BLE001
        start_span = None  # type: ignore[assignment]
        record_token_usage = None  # type: ignore[assignment]
        resolve_model_name = None  # type: ignore[assignment]

    model_name = resolve_model_name(role_name, model) if resolve_model_name else None
    if start_span is not None:
        with start_span(
            "llm.request",
            kind="client",
            attributes={
                "llm.role": role_name,
                "llm.model": model_name,
                "llm.request.temperature": temperature,
            },
        ) as span:
            response = model.invoke(list(messages or []))
            if record_token_usage is not None:
                record_token_usage(span, response, model=model_name)
            return str(getattr(response, "content", response))
    response = model.invoke(list(messages or []))
    return str(getattr(response, "content", response))


def _state_handler(fn: Any) -> Any:
    """Adapt an engine ``state -> update`` method to ``handler(NodeInvocation)``.

    The engine's custom node methods take the raw state mapping; the execution
    contract calls handlers with a :class:`~dag_schema.contract.NodeInvocation`.
    This wrapper bridges the two so custom nodes share the uniform contract.
    """
    from dag_schema import NodeResult

    def _handler(invocation: Any) -> Any:
        update = fn(dict(invocation.state))
        return NodeResult(update=dict(update or {}))

    _handler.__name__ = getattr(fn, "__name__", "state_handler")
    return _handler


class _WorkspaceEditService:
    """``workspace_edit`` service backed by the engine's coder implementation.

    The generic ``workspace_edit`` handler renders the prompt from the node's
    context bundle and calls ``edit(invocation, prompt=...)``; this adapter
    forwards that to :meth:`OrchestratorEngine.code_writer_node` so the compiled
    graph keeps the exact worker behaviour (tool loop, validation, diff capture).
    """

    def __init__(self, engine: OrchestratorEngine) -> None:
        self._engine = engine
        self._last_update: Optional[Dict[str, Any]] = None

    def edit(self, invocation: Any, prompt: Optional[str] = None) -> str:
        update = self._engine.code_writer_node(dict(invocation.state), prompt=prompt)
        self._last_update = update
        return str(update.get("validation_output", ""))

    def diff(self, invocation: Any) -> str:
        update = self._last_update
        if update is None:
            update = self._engine.code_writer_node(dict(invocation.state))
            self._last_update = update
        return str(update.get("diff", ""))


class _ReviewService:
    """``review`` service backed by the engine's reviewer implementation."""

    def __init__(self, engine: OrchestratorEngine) -> None:
        self._engine = engine

    def __call__(self, invocation: Any, prompt: Optional[str] = None) -> Dict[str, Any]:
        return self._engine.reviewer_node(dict(invocation.state), prompt=prompt)


def _bundled_pipeline_path() -> Path:
    """Return the pipeline YAML bundled with the orchestrator package."""
    return Path(__file__).resolve().parent.parent / "pipelines" / "orchestrator.yaml"


def _default_pipeline_path(repo_root: Optional[str | Path]) -> Path:
    """Return the orchestrator pipeline YAML path to load.

    Prefers ``<repo_root>/pipelines/orchestrator.yaml`` (so a project can ship
    its own pipeline).  When the project does not ship one, the pipeline
    bundled with the orchestrator package is used; that substitution is the
    temporary compatibility fallback documented in :mod:`dag_schema.fallback`
    and is only taken when ``AGENTIC_DAG_FALLBACK`` is enabled.
    """
    project_pipeline = (
        Path(repo_root).resolve() / "pipelines" / "orchestrator.yaml"
        if repo_root is not None
        else None
    )
    return resolve_pipeline_path(project_pipeline, _bundled_pipeline_path())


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
    implementations and generic verbs are backed by the engine's services.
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

    return DagCompiler(
        dag,
        contract=contract,
        services=services,
        repo_root=context_root,
        interactive=interactive,
        checkpointer=checkpointer,
        context_payloads=context_payloads,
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
