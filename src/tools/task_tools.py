"""Task- and plan-oriented support functions wrapped by the ``task_manager`` role.

Like :mod:`tools.memory_tools`, every function accepts an injected
:class:`storage.task_store.PlanStore` so callers own dependency wiring.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from storage.task_store import PlanStore, validate_plan
from tools.contract import tool_error, tool_ok


def get_plan(store: PlanStore, plan_id: str) -> Dict[str, Any]:
    """Fetch a plan with its ordered tasks."""
    try:
        plan = store.get_plan(plan_id)
        if plan is None:
            return tool_error(f"Plan '{plan_id}' not found.")
        tasks = store.list_tasks(plan_id)
    except Exception as exc:  # noqa: BLE001 - report through output contract
        return tool_error(str(exc))
    return tool_ok(
        f"Plan '{plan_id}' has {len(tasks)} task(s).",
        {"plan": plan, "tasks": tasks},
    )


def list_plans(store: PlanStore, project: Optional[str] = None) -> Dict[str, Any]:
    """List plans, optionally scoped to a project."""
    try:
        plans = store.list_plans(project)
    except Exception as exc:  # noqa: BLE001 - report through output contract
        return tool_error(str(exc))
    return tool_ok(f"Found {len(plans)} plan(s).", plans)


def upsert_plan(store: PlanStore, plan_id: str, **fields: Any) -> Dict[str, Any]:
    """Create or update a plan."""
    try:
        plan = store.upsert_plan(plan_id, **fields)
    except Exception as exc:  # noqa: BLE001 - report through output contract
        return tool_error(str(exc))
    return tool_ok(f"Saved plan '{plan_id}'.", plan)


def upsert_tasks(
    store: PlanStore,
    plan_id: str,
    tasks: Sequence[Dict[str, Any]],
    *,
    author: str = "task_manager",
) -> Dict[str, Any]:
    """Replace a plan's full ordered task list atomically."""
    try:
        saved = store.replace_plan_tasks(plan_id, tasks, author=author)
    except Exception as exc:  # noqa: BLE001 - report through output contract
        return tool_error(str(exc))
    return tool_ok(f"Saved {len(saved)} task(s) on plan '{plan_id}'.", saved)


def update_task(
    store: PlanStore, plan_id: str, task_id: str, **fields: Any
) -> Dict[str, Any]:
    """Partially update a task."""
    try:
        task = store.update_task(plan_id, task_id, **fields)
    except Exception as exc:  # noqa: BLE001 - report through output contract
        return tool_error(str(exc))
    if task is None:
        return tool_error(f"Task '{task_id}' not found on plan '{plan_id}'.")
    return tool_ok(f"Updated task '{task_id}'.", task)


def set_task_status(
    store: PlanStore,
    plan_id: str,
    task_id: str,
    *,
    status: Optional[str] = None,
    notes: Optional[str] = None,
) -> Dict[str, Any]:
    """Update task status and/or notes with note history."""
    try:
        task = store.update_task_status(
            plan_id, task_id, status=status, notes=notes
        )
    except Exception as exc:  # noqa: BLE001 - report through output contract
        return tool_error(str(exc))
    if task is None:
        return tool_error(f"Task '{task_id}' not found on plan '{plan_id}'.")
    return tool_ok(f"Task '{task_id}' status is '{task['status']}'.", task)


def delete_task(store: PlanStore, plan_id: str, task_id: str) -> Dict[str, Any]:
    """Delete a task and compact remaining positions."""
    try:
        removed = store.delete_task(plan_id, task_id)
    except Exception as exc:  # noqa: BLE001 - report through output contract
        return tool_error(str(exc))
    if not removed:
        return tool_error(f"Task '{task_id}' not found on plan '{plan_id}'.")
    return tool_ok(f"Deleted task '{task_id}' from plan '{plan_id}'.")


def pending_tasks(
    store: PlanStore,
    plan_id: str,
    *,
    ready_only: bool = False,
) -> Dict[str, Any]:
    """Return pending tasks annotated with readiness."""
    try:
        tasks = store.get_pending_tasks(plan_id, ready_only=ready_only)
    except Exception as exc:  # noqa: BLE001 - report through output contract
        return tool_error(str(exc))
    return tool_ok(
        f"Found {len(tasks)} pending task(s) on plan '{plan_id}'.", tasks
    )


def validate(store: PlanStore, plan_id: str) -> Dict[str, Any]:
    """Validate plan ordering, ids, and dependency integrity."""
    result = validate_plan(store, plan_id)
    if not result["valid"]:
        return tool_error(
            "; ".join(result["errors"]) or "plan validation failed",
            summary=f"Plan '{plan_id}' failed validation.",
        )
    return tool_ok(
        f"Plan '{plan_id}' is valid with {result['task_count']} task(s).",
        result,
    )


def execute_sql(
    store: PlanStore,
    sql: str,
    params: Optional[Sequence[Any]] = None,
) -> Dict[str, Any]:
    """Execute ad-hoc SQL for explicit debugging or repair requests."""
    try:
        result = store.execute_sql(sql, params)
    except Exception as exc:  # noqa: BLE001 - report through output contract
        return tool_error(str(exc))
    return tool_ok(
        f"SQL affected {result['rowcount']} row(s).", result
    )
