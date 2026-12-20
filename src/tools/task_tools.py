"""Task- and plan-oriented support functions wrapped by the ``task_manager`` role.

Like :mod:`tools.memory_tools`, every function accepts an injected
:class:`storage.task_store.PlanStore` so callers own dependency wiring.

Identity follows ``docs/decisions/0005-canonical-task-identity-and-child-references.md``:
task dictionaries carry ``task_key`` (the surrogate identity), ``task_id`` (the
per-plan label) and ``plan_id`` (the scope). Task-targeting operations require a
non-empty ``plan_id`` and accept ``task_ref`` as either form, always resolving it
inside that plan. Storage logic stays in :class:`storage.task_store.PlanStore`.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from storage.task_store import PlanStore, validate_plan as _validate_plan
from tools.contract import tool_error, tool_ok


def task_payload(task: Dict[str, Any]) -> Dict[str, Any]:
    """Return ``task`` with the canonical ``task_key``/``task_id``/``plan_id`` keys.

    Shared by the task tools and by the worker, reviewer, and merge pipelines so
    every consumer reads the same identity keys.
    """
    payload = dict(task)
    task_key = payload.get("task_key", payload.get("task_pk"))
    if task_key is None:
        task_key = payload.get("task_surrogate_id")
    if task_key is not None:
        payload["task_key"] = int(task_key)
    label = payload.get("task_id") or payload.get("id")
    if label is not None:
        payload["task_id"] = str(label)
        payload.setdefault("id", str(label))
    payload.pop("task_pk", None)
    payload.pop("task_surrogate_id", None)
    return payload


def _require_plan_id(plan_id: Any) -> Optional[str]:
    """Return the stripped plan id, or ``None`` when it is missing/blank."""
    text = str(plan_id or "").strip()
    return text or None


def _plan_error(operation: str) -> Dict[str, Any]:
    return tool_error(f"{operation} requires a non-empty plan_id.")


def _payloads(tasks: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [task_payload(task) for task in tasks]


def get_plan(store: PlanStore, plan_id: str) -> Dict[str, Any]:
    """Fetch a plan with its ordered tasks."""
    resolved = _require_plan_id(plan_id)
    if resolved is None:
        return _plan_error("get_plan")
    try:
        plan = store.get_plan(resolved)
        if plan is None:
            return tool_error(f"Plan '{resolved}' not found.")
        tasks = store.list_tasks(resolved)
    except Exception as exc:  # noqa: BLE001 - report through output contract
        return tool_error(str(exc))
    return tool_ok(
        f"Plan '{resolved}' has {len(tasks)} task(s).",
        {"plan": plan, "tasks": _payloads(tasks)},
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
    resolved = _require_plan_id(plan_id)
    if resolved is None:
        return _plan_error("upsert_tasks")
    try:
        saved = store.replace_plan_tasks(resolved, list(tasks), author=author)
    except Exception as exc:  # noqa: BLE001 - report through output contract
        return tool_error(str(exc))
    return tool_ok(
        f"Saved {len(saved)} task(s) on plan '{resolved}'.", _payloads(saved)
    )


def update_task(
    store: PlanStore, plan_id: str, task_ref: Any, **fields: Any
) -> Dict[str, Any]:
    """Partially update a task selected by surrogate ``task_key`` or label."""
    resolved = _require_plan_id(plan_id)
    if resolved is None:
        return _plan_error("update_task")
    try:
        task = store.update_task(resolved, task_ref, **fields)
    except Exception as exc:  # noqa: BLE001 - report through output contract
        return tool_error(str(exc))
    if task is None:
        return tool_error(
            f"Task '{task_ref}' not found on plan '{resolved}'."
        )
    return tool_ok(f"Updated task '{task['task_id']}'.", task_payload(task))


def set_task_status(
    store: PlanStore,
    plan_id: str,
    task_ref: Any,
    *,
    status: Optional[str] = None,
    notes: Optional[str] = None,
) -> Dict[str, Any]:
    """Update task status and/or notes with note history."""
    resolved = _require_plan_id(plan_id)
    if resolved is None:
        return _plan_error("set_task_status")
    try:
        task = store.update_task_status(
            resolved, task_ref, status=status, notes=notes
        )
    except Exception as exc:  # noqa: BLE001 - report through output contract
        return tool_error(str(exc))
    if task is None:
        return tool_error(
            f"Task '{task_ref}' not found on plan '{resolved}'."
        )
    return tool_ok(
        f"Task '{task['task_id']}' status is '{task['status']}'.",
        task_payload(task),
    )


def delete_task(store: PlanStore, plan_id: str, task_ref: Any) -> Dict[str, Any]:
    """Delete a task and compact remaining positions."""
    resolved = _require_plan_id(plan_id)
    if resolved is None:
        return _plan_error("delete_task")
    try:
        removed = store.delete_task(resolved, task_ref)
    except Exception as exc:  # noqa: BLE001 - report through output contract
        return tool_error(str(exc))
    if not removed:
        return tool_error(
            f"Task '{task_ref}' not found on plan '{resolved}'."
        )
    return tool_ok(f"Deleted task '{task_ref}' from plan '{resolved}'.")


def pending_tasks(
    store: PlanStore,
    plan_id: str,
    *,
    ready_only: bool = False,
) -> Dict[str, Any]:
    """Return pending tasks annotated with readiness."""
    resolved = _require_plan_id(plan_id)
    if resolved is None:
        return _plan_error("pending_tasks")
    try:
        tasks = store.get_pending_tasks(resolved, ready_only=ready_only)
    except Exception as exc:  # noqa: BLE001 - report through output contract
        return tool_error(str(exc))
    return tool_ok(
        f"Found {len(tasks)} pending task(s) on plan '{resolved}'.",
        _payloads(tasks),
    )


def validate(store: PlanStore, plan_id: str) -> Dict[str, Any]:
    """Validate plan ordering, ids, and dependency integrity."""
    resolved = _require_plan_id(plan_id)
    if resolved is None:
        return _plan_error("validate")
    result = _validate_plan(store, resolved)
    if not result["valid"]:
        return tool_error(
            "; ".join(result["errors"]) or "plan validation failed",
            summary=f"Plan '{resolved}' failed validation.",
        )
    return tool_ok(
        f"Plan '{resolved}' is valid with {result['task_count']} task(s).",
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
