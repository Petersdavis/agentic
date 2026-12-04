"""Planner node execution logic."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    from memory import format_memories_for_prompt
    from plan_manager import (
        apply_proposed_plan,
        load_plan_data,
        read_task_spec,
        update_task_scratch_notes,
        update_task_status,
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
        update_task_scratch_notes,
        update_task_status,
        validate_and_repair_dependencies,
    )
    from ..skills import format_skill_suggestions_log, suggest_skills_for_task
    from ..state import AgentState
from workspace import WorkspaceManager


def planner_node_exec(
    state: AgentState,
    plan_id: str,
    workspace_manager: WorkspaceManager,
    telemetry: Optional[Any] = None,
    memory_subsystem: Optional[Any] = None,
    store: Optional[Any] = None,
    skills_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Reads unified SQLite plan, applies approved changes, and selects the next pending task."""
    initial_data = load_plan_data(plan_id, store=store)
    if initial_data is None:
        raise FileNotFoundError(
            f"No plan '{plan_id}' found in SQLite store. Planner must initialize the plan."
        )

    target_task_ids: List[str] = list(state.get("target_task_ids") or [])

    # Apply approved proposed plan if present
    proposed_plan = state.get("proposed_plan")
    if proposed_plan and not proposed_plan.get("applied"):
        expanded = apply_proposed_plan(plan_id, proposed_plan, store=store)
        if target_task_ids and expanded:
            expanded_targets: List[str] = []
            for tid in target_task_ids:
                expanded_targets.extend(expanded.get(tid, [tid]))
            target_task_ids = expanded_targets

    # Validate/repair the dependency graph handed off from the groomer.
    repair_report = validate_and_repair_dependencies(plan_id, store=store)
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

    data = load_plan_data(plan_id, store=store) or {"tasks": []}
    tasks = data.get("tasks", [])
    task_by_id = {t["id"]: t for t in tasks if t.get("id")}

    # Build set of completed task IDs
    done_ids = {t["id"] for t in tasks if t.get("status") == "done"}

    selected_task = None
    if target_task_ids:
        target_set = set(target_task_ids)
        ordered_candidates = [
            task_by_id[tid] for tid in target_task_ids if tid in task_by_id
        ]
        for task in ordered_candidates:
            if task.get("status") == "pending":
                depends_on = task.get("depends_on", [])
                # Respect ordering among selected tasks without stalling on unselected backlog items
                if all(dep in done_ids for dep in depends_on if dep in target_set):
                    selected_task = task
                    break
        relevant_pending = [
            t for t in ordered_candidates if t.get("status") == "pending"
        ]
    else:
        # Select next pending unblocked task (Strict Serial Order)
        for task in tasks:
            if task.get("status") == "pending":
                depends_on = task.get("depends_on", [])
                if all(dep in done_ids for dep in depends_on):
                    selected_task = task
                    break
        relevant_pending = [t for t in tasks if t.get("status") == "pending"]

    if not selected_task:
        workspace_manager.commit_repo_changes("chore(plan): update plan status")
        if relevant_pending:
            blockers = {
                t["id"]: [d for d in t.get("depends_on", []) if d not in done_ids]
                for t in relevant_pending
            }
            detail = "; ".join(
                f"{tid} blocked by {deps}" for tid, deps in blockers.items()
            )
            if telemetry:
                telemetry.log_orchestrator(
                    f"Plan STALLED: {len(relevant_pending)} pending task(s) have unsatisfied "
                    f"dependencies. {detail}"
                )
            return {
                "tasks": tasks,
                "target_task_ids": target_task_ids,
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
            "target_task_ids": target_task_ids,
            "current_task_id": "",
            "review_status": "COMPLETED",
            "logs": state.get("logs", [])
            + repair_logs
            + ["No pending unblocked tasks found."],
        }

    task_id = selected_task["id"]
    task_spec = read_task_spec(task_id, plan_id, store=store)
    if not task_spec.get("requirements") and selected_task.get("requirements"):
        task_spec["requirements"] = selected_task["requirements"]

    # Mark in_progress in SQLite
    update_task_status(task_id, "in_progress", plan_id, store=store)
    update_task_scratch_notes(
        task_id,
        "Provisioning ephemeral workspace and starting execution.",
        status="in_progress",
        plan_id=plan_id,
        store=store,
    )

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
        "target_task_ids": target_task_ids,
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
