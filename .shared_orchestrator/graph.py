"""Production LangGraph StateGraph implementation for agentic orchestrator."""

from __future__ import annotations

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
from groomer import KNOWN_CREDENTIAL_MAP, groomer_node_exec, human_review_node_exec
from memory import MemoryEmbedder, MemorySubsystem
from memory_agent import MinimalContextMemoryAgent, memory_agent_node_exec
from nodes.planner import planner_node_exec
from nodes.reviewer import reviewer_node_exec
from nodes.worker import code_writer_node_exec, execute_worker_tool
from plan_manager import (
    DEFAULT_PROGRESS_FILE, apply_proposed_plan, get_task_from_progress,
    read_task_spec, run_jq_update_progress, run_jq_update_status, update_task_scratch_notes,
)
from plan_store import PlanStore, sync_progress_json_to_sqlite_if_changed
from state import AgentState
from store import OrchestratorStore, bootstrap_store
from telemetry import get_telemetry, init_telemetry
from workspace import EphemeralWorkspace, WorkspaceManager


class OrchestratorEngine:
    """Encapsulates node execution logic for the LangGraph StateGraph."""

    def __init__(
        self,
        repo_root: Optional[str | Path] = None,
        progress_file: Optional[str | Path] = None,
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
        self.progress_file = Path(progress_file).resolve() if progress_file else (self.repo_root / DEFAULT_PROGRESS_FILE)
        self.workspace_manager = workspace_manager or WorkspaceManager(repo_root=self.repo_root)
        self.validation_runner = validation_runner
        self.interactive = interactive
        self.skills_dir = Path(skills_dir).resolve() if skills_dir is not None else None
        logs_dir = (self.progress_file.parent / "logs").resolve()
        existing_tel = get_telemetry()
        if existing_tel is not None and existing_tel.logs_dir == logs_dir:
            self.telemetry = existing_tel
        else:
            self.telemetry = init_telemetry(logs_dir)
        self.store = store or bootstrap_store(
            db_path=db_path,
            repo_root=self.repo_root,
            progress_file=self.progress_file,
        )
        self.plan_store = PlanStore(store=self.store)
        if self.progress_file.is_file():
            sync_progress_json_to_sqlite_if_changed(
                self.progress_file,
                store=self.store,
                include_tasks_dir=False,
            )
        self.memory = memory_subsystem or MemorySubsystem(
            store=self.store,
            embedder=embedder,
        )
        self.memory_agent = memory_agent or MinimalContextMemoryAgent(self.memory)

    def _write_issue_report(self, *args: Any, **kwargs: Any) -> None:
        write_circuit_breaker_issue(*args, **kwargs)

    def _apply_proposed_plan(self, proposed_plan: Dict[str, Any]) -> None:
        apply_proposed_plan(self.progress_file, proposed_plan, store=self.store)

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
        return groomer_node_exec(state, self.progress_file, self.telemetry, store=self.store)

    def human_review_node(self, state: AgentState) -> Dict[str, Any]:
        return human_review_node_exec(state, self.interactive)

    def planner_node(self, state: AgentState) -> Dict[str, Any]:
        return planner_node_exec(
            state,
            self.progress_file,
            self.workspace_manager,
            self.telemetry,
            memory_subsystem=self.memory,
            store=self.store,
            skills_dir=self.skills_dir,
        )

    def code_writer_node(self, state: AgentState) -> Dict[str, Any]:
        return code_writer_node_exec(
            state, self.repo_root, self.progress_file, self.workspace_manager, self.validation_runner, self.telemetry, store=self.store
        )

    def memory_agent_node(self, state: AgentState) -> Dict[str, Any]:
        return memory_agent_node_exec(
            state, self.repo_root, self.memory_agent, self.telemetry
        )

    def reviewer_node(self, state: AgentState) -> Dict[str, Any]:
        return reviewer_node_exec(
            state, self.repo_root, self.progress_file, self.workspace_manager, self.validation_runner, self.telemetry, store=self.store
        )


def should_continue_reviewer(state: AgentState) -> str:
    """Evaluate routing after reviewer node."""
    status = state.get("review_status", "")
    return "planner" if status == "APPROVED" else ("code_writer" if status == "REJECTED" else END)


def should_continue_planner(state: AgentState) -> str:
    """Evaluate routing after planner node."""
    if not state.get("current_task_id") or state.get("review_status") in ("COMPLETED", "STALLED"):
        return END
    return "code_writer"


def should_continue_groomer_review(state: AgentState) -> str:
    """Evaluate routing after human review of grooming proposal."""
    return "planner" if state.get("groomer_approved", False) else "groomer"


def create_orchestrator_graph(
    repo_root: Optional[str | Path] = None,
    progress_file: Optional[str | Path] = None,
    workspace_manager: Optional[WorkspaceManager] = None,
    validation_runner: Optional[Any] = None,
    interactive: bool = False,
    checkpointer: Optional[Any] = None,
    **kwargs: Any,
):
    """Factory creating a compiled LangGraph StateGraph workflow."""
    engine = OrchestratorEngine(
        repo_root=repo_root, progress_file=progress_file, workspace_manager=workspace_manager,
        validation_runner=validation_runner, interactive=interactive, **kwargs,
    )

    workflow = StateGraph(AgentState)
    for name, fn in [
        ("groomer", engine.groomer_node), ("human_review", engine.human_review_node),
        ("planner", engine.planner_node), ("code_writer", engine.code_writer_node),
        ("memory_agent", engine.memory_agent_node), ("reviewer", engine.reviewer_node),
    ]:
        workflow.add_node(name, fn)

    workflow.set_entry_point("groomer")
    workflow.add_edge("groomer", "human_review")
    workflow.add_conditional_edges("human_review", should_continue_groomer_review, {"planner": "planner", "groomer": "groomer"})
    workflow.add_conditional_edges("planner", should_continue_planner, {END: END, "code_writer": "code_writer"})
    workflow.add_edge("code_writer", "memory_agent")
    workflow.add_edge("memory_agent", "reviewer")
    workflow.add_conditional_edges("reviewer", should_continue_reviewer, {END: END, "planner": "planner", "code_writer": "code_writer"})

    return workflow.compile(checkpointer=checkpointer or (MemorySaver() if interactive else None))


# Default singleton instance for direct CLI / script imports
app = create_orchestrator_graph()