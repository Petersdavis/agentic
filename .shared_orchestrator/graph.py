"""Production LangGraph StateGraph implementation for agentic orchestrator."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, Optional

# Ensure package directory is on sys.path for direct module imports
pkg_dir = str(Path(__file__).resolve().parent)
if pkg_dir not in sys.path:
    sys.path.insert(0, pkg_dir)

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, StateGraph

from circuit_breaker import write_circuit_breaker_issue
from groomer import groomer_node_exec
from memory import MemoryEmbedder, MemorySubsystem
from memory_agent import MinimalContextMemoryAgent
from nodes.delegator import delegator_node_exec
from nodes.reviewer import reviewer_node_exec
from nodes.worker import code_writer_node_exec, execute_worker_tool
from plan_manager import apply_proposed_plan
from plan_store import PlanStore, derive_plan_id
from state import AgentState
from store import OrchestratorStore, bootstrap_store
from telemetry import get_telemetry, init_telemetry
from workspace import EphemeralWorkspace, WorkspaceManager


class OrchestratorEngine:
    """Supplies the runtime services consumed by the orchestrator nodes."""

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

    def task_delegator_node(self, state: AgentState) -> Dict[str, Any]:
        return delegator_node_exec(
            state,
            self.plan_id,
            self.workspace_manager,
            self.telemetry,
            memory_subsystem=self.memory,
            store=self.store,
            skills_dir=self.skills_dir,
        )

    def code_writer_node(
        self,
        state: AgentState,
        prompt: Optional[str] = None,
        system_prompt: Optional[str] = None,
    ) -> Dict[str, Any]:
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

    def memory_agent_node(self, state: AgentState) -> Dict[str, Any]:
        validation_output = str(state.get("validation_output") or "")
        if not validation_output.strip():
            return {"memory_curation": "", "logs": state.get("logs", [])}

        outcomes = self.memory_agent.curate_logs(
            validation_output,
            project=str(self.repo_root.name or "default"),
            task_id=str(state.get("current_task_id") or "") or None,
            attempt=state.get("attempt_count"),
            log_stream="worker.log",
            source_type="worker_log",
            telemetry=self.telemetry,
        )
        return {
            "memory_curation": json.dumps([outcome.to_dict() for outcome in outcomes], indent=2, default=str),
            "logs": state.get("logs", []) + [f"[Memory Agent] Curated {len(outcomes)} memory candidate(s)."],
        }

    def memory_post_merge_node(self, state: AgentState) -> Dict[str, Any]:
        merged_diff = str(state.get("merged_diff") or "")
        merged_files = state.get("merged_files") or []
        merge_commit_sha = str(state.get("merge_commit_sha") or "")
        current_task = state.get("current_task") or {}

        summary = [
            "Post-merge memory summary.",
            f"Task: {current_task.get('id') or current_task.get('title') or 'unknown'}",
            f"Commit: {merge_commit_sha or 'unknown'}",
        ]
        if merged_files:
            summary.append(f"Files: {', '.join(str(item) for item in merged_files)}")
        if merged_diff:
            summary.append("Merged diff captured for memory retention.")
        return {"memory_summary": "\n".join(summary)}


def _task_delegator_route(state: AgentState) -> str:
    if not state.get("current_task_id") or state.get("review_status") in {"COMPLETED", "STALLED"}:
        return "exhausted"
    return "has_task"


def _review_route(state: AgentState) -> str:
    status = str(state.get("review_status") or "").upper()
    if status == "APPROVED":
        return "approved"
    if status == "REJECTED":
        return "rejected"
    if status == "BLOCKED":
        return "blocked"
    return "__default__"


def create_orchestrator_graph(
    repo_root: Optional[str | Path] = None,
    plan_id: Optional[str] = None,
    workspace_manager: Optional[WorkspaceManager] = None,
    validation_runner: Optional[Any] = None,
    interactive: bool = False,
    checkpointer: Optional[Any] = None,
    **kwargs: Any,
):
    """Create the hardcoded LangGraph workflow for the orchestrator."""
    engine = OrchestratorEngine(
        repo_root=repo_root,
        plan_id=plan_id,
        workspace_manager=workspace_manager,
        validation_runner=validation_runner,
        interactive=interactive,
        **kwargs,
    )

    workflow = StateGraph(AgentState)
    workflow.add_node("task_delegator", engine.task_delegator_node)
    workflow.add_node("code_writer", engine.code_writer_node)
    workflow.add_node("memory_agent", engine.memory_agent_node)
    workflow.add_node("reviewer", engine.reviewer_node)
    workflow.add_node("memory_post_merge", engine.memory_post_merge_node)

    workflow.set_entry_point("task_delegator")
    workflow.add_conditional_edges(
        "task_delegator",
        _task_delegator_route,
        {
            "exhausted": END,
            "has_task": "code_writer",
        },
    )
    workflow.add_edge("code_writer", "memory_agent")
    workflow.add_edge("memory_agent", "reviewer")
    workflow.add_conditional_edges(
        "reviewer",
        _review_route,
        {
            "approved": "memory_post_merge",
            "rejected": "code_writer",
            "blocked": END,
            "__default__": END,
        },
    )
    workflow.add_edge("memory_post_merge", "task_delegator")

    cp = checkpointer
    if cp is None and interactive:
        cp = MemorySaver()
    return workflow.compile(checkpointer=cp)


# Default singleton instance for direct CLI / script imports
app = create_orchestrator_graph()
