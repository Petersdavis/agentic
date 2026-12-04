"""Planner node execution logic."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Optional

try:
    from memory import format_memories_for_prompt
    from plan_manager import (
        apply_proposed_plan,
        load_plan_data,
        read_task_spec,
        run_jq_update_status,
        update_task_scratch_notes,
        validate_and_repair_dependencies,
    )
    from skills import format_skill_suggestions_log, suggest_skills_for_task
    from state import AgentState
except ImportError:
    from ..memory import format_memories_for_prompt
    from ..plan_manager import (
        apply_proposed_plan,
        load_plan_data,
        read_task_spec,
        run_jq_update_status,
        update_task_scratch_notes,
        validate_and_repair_dependencies,
    )
    from ..skills import format_skill_suggestions_log, suggest_skills_for_task
    from ..state import AgentState
from workspace import WorkspaceManager


def planner_node_exec(
    state: AgentState,
    progress_file: Path,
    workspace_manager: WorkspaceManager,
    telemetry: Optional[Any] = None,
    memory_subsystem: Optional[Any] = None,
    store: Optional[Any] = None,
    skills_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Reads unified SQLite plan (or progress.json), applies approved changes, and selects next task."""
    initial_data = load_plan_data(progress_file, store=store)
    if initial_data is None:
        raise FileNotFoundError(
            f"No plan found in SQLite or at {progress_file}. Planner must initialize the plan."
        )

    # Apply approved proposed plan if present
    proposed_plan = state.get("proposed_plan")
    if proposed_plan and not proposed_plan.get("applied"):
        apply_proposed_plan(progress_file, proposed_plan, store=store)

    # Validate/repair the dependency graph handed off from the groomer.
    repair_report = validate_and_repair_dependencies(progress_file, store=store)
    repair_logs: list[str] = []
    if repair_report.get("repaired"):
        if repair_report["duplicates_removed"]:
            repair_logs.append(
                f"[Planner] Removed duplicate task ids: {repair_report['duplicates_removed']}"
            )
        if repair_report["self_deps_removed"]:
            repair_logs.append(
                f"[Planner] Removed self-dependencies: {repair_report['self_deps_removed']}"
            )
        for r in repair_report["deps_remapped"]:
            repair_logs.append(
                f"[Planner] Remapped dependency '{r['from']}' -> '{r['to']}' for task '{r['task']}'."
            )
        for r in repair_report["deps_dropped"]:
            repair_logs.append(
                f"[Planner] Dropped unresolvable dependency '{r['dep']}' on task '{r['task']}'."
            )
        for r in repair_report["cycles_broken"]:
            repair_logs.append(
                f"[Planner] Broke dependency cycle: '{r['task']}' -> '{r['dep']}'."
            )
        if telemetry:
            for line in repair_logs:
                telemetry.log_orchestrator(line)

    data = load_plan_data(progress_file, store=store) or {"tasks": []}
    tasks = data.get("tasks", [])

    # Build set of completed task IDs
    done_ids = {t["id"] for t in tasks if t.get("status") == "done"}

    # Select next pending unblocked task (Strict Serial Order)
    selected_task = None
    for task in tasks:
        if task.get("status") == "pending":
            depends_on = task.get("depends_on", [])
            if all(dep in done_ids for dep in depends_on):
                selected_task = task
                break

    if not selected_task:
        workspace_manager.commit_repo_changes("chore(plan): update plan status")
        pending_tasks = [t for t in tasks if t.get("status") == "pending"]
        if pending_tasks:
            # Pending work exists but nothing is selectable -> the graph is stalled.
            # Report STALLED instead of COMPLETED so broken dependencies are visible.
            blockers = {
                t["id"]: [d for d in t.get("depends_on", []) if d not in done_ids]
                for t in pending_tasks
            }
            detail = "; ".join(
                f"{tid} blocked by {deps}" for tid, deps in blockers.items()
            )
            if telemetry:
                telemetry.log_orchestrator(
                    f"Plan STALLED: {len(pending_tasks)} pending task(s) have unsatisfied "
                    f"dependencies. {detail}"
                )
            return {
                "tasks": tasks,
                "current_task_id": "",
                "review_status": "STALLED",
                "logs": state.get("logs", [])
                + repair_logs
                + [f"[Planner] Plan stalled on unsatisfied dependencies: {detail}"],
            }

        if telemetry:
            telemetry.log_orchestrator("No pending unblocked tasks remaining. Plan completed.")
        return {
            "tasks": tasks,
            "current_task_id": "",
            "review_status": "COMPLETED",
            "logs": state.get("logs", [])
            + repair_logs
            + ["No pending unblocked tasks found."],
        }

    task_id = selected_task["id"]
    task_spec = read_task_spec(task_id, str(progress_file), store=store)
    if not task_spec.get("requirements") and selected_task.get("requirements"):
        task_spec["requirements"] = selected_task["requirements"]

    # Mark in_progress in SQLite + master progress.json
    run_jq_update_status(task_id, "in_progress", str(progress_file), store=store)
    update_task_scratch_notes(
        task_id,
        "Provisioning ephemeral workspace and starting execution.",
        status="in_progress",
        progress_file=str(progress_file),
        store=store,
    )

    # Commit planner changes (progress.json, decompositions, etc.) prior to workspacing
    workspace_manager.commit_repo_changes(
        f"chore(plan): start task '{task_id}'"
    )

    # Provision ephemeral Git worktree
    ws = workspace_manager.provision(task_id=task_id)

    # Orchestrator-level memory retrieval & context preparation
    project_name = str(data.get("project") or workspace_manager.repo_root.name or "default")
    retrieved_memories = []
    memory_context = ""
    if memory_subsystem is not None:
        try:
            retrieved_memories = memory_subsystem.retrieve_for_task(
                task_spec,
                project=project_name,
            )
            memory_context = format_memories_for_prompt(retrieved_memories)
            if retrieved_memories and telemetry:
                telemetry.log_orchestrator(
                    f"Retrieved {len(retrieved_memories)} relevant memory item(s) for task '{task_id}'."
                )
                if hasattr(telemetry, "log_memory"):
                    telemetry.log_memory(
                        f"Injected {len(retrieved_memories)} memory item(s) into task '{task_id}'."
                    )
        except Exception as exc:
            if telemetry:
                telemetry.log_orchestrator(
                    f"Warning: Memory retrieval skipped for '{task_id}': {exc}"
                )

    if memory_context:
        task_spec = dict(task_spec)
        task_spec["memory_context"] = memory_context

    # Orchestrator-side skill inference & logging from local curated skill files
    skill_suggestions = suggest_skills_for_task(task_spec, skills_dir=skills_dir)
    suggested_skill_ids = [s.skill_id for s in skill_suggestions]
    skill_log_line = format_skill_suggestions_log(task_id, skill_suggestions)

    task_spec = dict(task_spec)
    task_spec["suggested_skills"] = suggested_skill_ids

    if telemetry:
        telemetry.log_orchestrator(
            f"Assigned task '{task_id}' ({task_spec.get('title')}) on branch '{ws.branch_name}'."
        )
        telemetry.log_orchestrator(skill_log_line)

    return {
        "tasks": tasks,
        "current_task_id": task_id,
        "current_task": task_spec,
        "workspace_path": str(ws.worktree_path),
        "workspace_branch": ws.branch_name,
        "base_branch": ws.base_branch,
        "attempt_count": 0,
        "review_status": "PENDING",
        "feedback": "",
        "retrieved_memories": retrieved_memories,
        "memory_context": memory_context,
        "suggested_skills": suggested_skill_ids,
        "logs": state.get("logs", [])
        + repair_logs
        + [
            f"[Planner] Assigned {task_id} on branch {ws.branch_name}.",
            skill_log_line,
        ],
    }
