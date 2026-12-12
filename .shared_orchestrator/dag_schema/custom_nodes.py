"""Custom node registry and the orchestrator's built-in custom nodes.

When no generic verb fits, a node names a *custom* implementation.  Custom
nodes are registered as :class:`~dag_schema.verbs.CustomNodeSpec` objects that
map a YAML name (``custom: planner``) to a callable.

Two registration styles are supported:

1. **Dotted import path** — ``callable_path="nodes.planner:planner_node_exec"``.
   The callable is imported lazily on first use.
2. **Direct handler** — pass ``handler=`` to
   :meth:`~dag_schema.contract.ExecutionContract.register_custom_node` (or use
   :func:`register_custom_node` here) when the callable is already in scope.

Which current nodes stay custom?
--------------------------------
Only two nodes have behaviour that is genuinely special-purpose and would be
lossy to express as a generic verb:

``groomer``
    Multi-turn backlog grooming: reads the whole plan, proposes decompositions,
    flags missing credentials, writes a report and loops back on human
    feedback.  It is a *plan mutation* workflow, not a single prompt.
``planner``
    Task selection + dependency repair + ephemeral worktree provisioning +
    memory retrieval + skill inference, all in one atomic state transition.
    Splitting it into ``sql_query`` + ``workspace_edit`` + ``memory_lookup``
    would break the atomicity of "select task and provision its workspace".

Everything else is expressed with generic verbs:

======================  ==============================================
legacy node             generic replacement
======================  ==============================================
``human_review``        ``human_review`` verb
``code_writer``         ``workspace_edit`` verb (context-driven prompt)
``reviewer``            ``review`` verb (context-driven prompt)
``memory_agent``        ``llm_prompt`` verb (``[MEMORY]`` curation prompt)
======================  ==============================================

The ``memory_agent`` node used to be a custom node wrapping
:class:`memory_agent.MinimalContextMemoryAgent`.  Its only job was to render a
bounded curation prompt and call an LLM, which is exactly what ``llm_prompt``
does once the prompt material arrives through the node's ``context:`` bundle.
"""

from __future__ import annotations

import importlib
from typing import Any, Dict, Optional

from .contract import ContractError, NodeHandler
from .verbs import CustomNodeSpec

#: Custom node name -> spec for the current orchestrator pipeline.
ORCHESTRATOR_CUSTOM_NODES: Dict[str, CustomNodeSpec] = {
    "groomer": CustomNodeSpec(
        name="groomer",
        callable_path="groomer:groomer_node_exec",
        description=(
            "Multi-turn backlog grooming: proposes decompositions, flags missing "
            "credentials, writes a grooming report and loops on human feedback."
        ),
        inputs=("tasks", "target_task_ids", "proposed_plan", "groomer_feedback"),
        outputs=("grooming_report", "proposed_plan", "grooming_summary"),
        required_args=("plan_id",),
    ),
    "planner": CustomNodeSpec(
        name="planner",
        callable_path="nodes.planner:planner_node_exec",
        description=(
            "Select the next pending unblocked task, repair dependencies, "
            "provision an ephemeral worktree, retrieve memories and infer skills."
        ),
        inputs=("tasks", "target_task_ids", "proposed_plan"),
        outputs=(
            "current_task_id",
            "current_task",
            "workspace_path",
            "workspace_branch",
            "base_branch",
            "attempt_count",
            "review_status",
            "memory_context",
            "suggested_skills",
        ),
        required_args=("plan_id",),
    ),
}

#: Why each custom node is *not* expressed as a generic verb.
_CUSTOM_NODE_RATIONALE: Dict[str, str] = {
    "groomer": (
        "Plan-mutation workflow (read plan -> propose decompositions -> write "
        "report -> loop on human feedback); not a single prompt or query."
    ),
    "planner": (
        "Atomic 'select task + repair deps + provision worktree + retrieve "
        "memory + infer skills' transition; splitting it would break atomicity."
    ),
}

#: Legacy node name -> generic verb that replaced it (documentation + tests).
LEGACY_NODE_REPLACEMENTS: Dict[str, str] = {
    "human_review": "human_review",
    "code_writer": "workspace_edit",
    "reviewer": "review",
    "memory_agent": "llm_prompt",
}


def orchestrator_custom_nodes() -> Dict[str, CustomNodeSpec]:
    """Return a fresh mapping of the orchestrator's custom node specs."""
    return dict(ORCHESTRATOR_CUSTOM_NODES)


def custom_node_rationale() -> Dict[str, str]:
    """Return ``name -> reason`` explaining why each node stays custom."""
    return dict(_CUSTOM_NODE_RATIONALE)


def legacy_node_replacements() -> Dict[str, str]:
    """Return ``legacy node -> generic verb`` for the migrated nodes."""
    return dict(LEGACY_NODE_REPLACEMENTS)


def load_callable(callable_path: str) -> NodeHandler:
    """Import and return the callable named by a dotted ``module:attr`` path.

    ``callable_path`` must be ``"module:attr"`` (or ``"module.attr"``).  The
    module is imported with the standard import machinery, so modules under
    ``.shared_orchestrator`` resolve as top-level modules (the orchestrator
    puts that directory on ``sys.path``).
    """
    if not isinstance(callable_path, str) or not callable_path.strip():
        raise ContractError("callable_path must be a non-empty string")
    path = callable_path.strip()
    if ":" in path:
        module_name, _, attr_path = path.partition(":")
    else:
        module_name, _, attr_path = path.rpartition(".")
    if not module_name or not attr_path:
        raise ContractError(
            f"callable_path {callable_path!r} must be 'module:attr' or 'module.attr'"
        )
    try:
        module = importlib.import_module(module_name)
    except ImportError as exc:
        raise ContractError(
            f"cannot import module {module_name!r} for callable {callable_path!r}: {exc}"
        ) from exc
    target: Any = module
    for part in attr_path.split("."):
        try:
            target = getattr(target, part)
        except AttributeError as exc:
            raise ContractError(
                f"module {module_name!r} has no attribute {attr_path!r}"
            ) from exc
    if not callable(target):
        raise ContractError(f"callable_path {callable_path!r} does not resolve to a callable")
    return target


def register_custom_node(
    registry: Any,
    spec: CustomNodeSpec,
    handler: Optional[NodeHandler] = None,
) -> None:
    """Register ``spec`` (and optional ``handler``) on an ``ExecutionContract``."""
    if not hasattr(registry, "register_custom_node"):
        raise ContractError(
            f"{type(registry).__name__} is not an ExecutionContract-like registry"
        )
    registry.register_custom_node(spec, handler)


__all__ = [
    "LEGACY_NODE_REPLACEMENTS",
    "ORCHESTRATOR_CUSTOM_NODES",
    "custom_node_rationale",
    "legacy_node_replacements",
    "load_callable",
    "orchestrator_custom_nodes",
    "register_custom_node",
]
