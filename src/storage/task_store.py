"""Plan and task persistence repository.

Owns the ``plans``, ``tasks``, ``task_dependencies``, and ``task_notes``
tables. Follows the repository pattern on top of
:class:`storage.sqlite.SqliteStore`: every public method accepts plain
dictionaries and returns plain dictionaries, which keeps this module free of
LLM or transport concerns.
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any, Dict, List, Optional, Sequence

from storage.migrations import utc_now_iso
from storage.schema import TASK_STATUSES
from storage.sqlite import SqliteStore

_CORE_TASK_KEYS = frozenset(
    {
        "id",
        "title",
        "phase",
        "status",
        "requirements",
        "context",
        "depends_on",
        "notes",
    }
)


def derive_plan_id(project_name: Optional[str] = None) -> str:
    """Derive a stable slugified plan identifier from a project or plan name."""
    if project_name and str(project_name).strip():
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(project_name).strip())
        slug = slug.strip("-").lower()
        if slug:
            return slug
    return "default"


class PlanStore:
    """SQLite-backed plan and task repository."""

    def __init__(self, store: SqliteStore) -> None:
        self._store = store
        self._store.sync_builtin_migrations()

    @property
    def store(self) -> SqliteStore:
        return self._store

    # -- plans -----------------------------------------------------------

    def upsert_plan(
        self,
        plan_id: str,
        *,
        project: Optional[str] = None,
        title: str = "",
        description: str = "",
        status_values: Optional[Sequence[str]] = None,
        source_path: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Create or update a plan record and return it."""
        now = utc_now_iso()
        resolved_project = (project or plan_id).strip() or "default"
        with self._store.transaction() as connection:
            connection.execute(
                """
                INSERT INTO plans (
                    id, project, title, description, status_values_json,
                    source_path, metadata_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    project = excluded.project,
                    title = CASE WHEN excluded.title != ''
                        THEN excluded.title ELSE plans.title END,
                    description = CASE WHEN excluded.description != ''
                        THEN excluded.description ELSE plans.description END,
                    status_values_json = excluded.status_values_json,
                    source_path = COALESCE(excluded.source_path, plans.source_path),
                    metadata_json = excluded.metadata_json,
                    updated_at = excluded.updated_at;
                """,
                (
                    plan_id,
                    resolved_project,
                    title,
                    description,
                    json.dumps(list(status_values or TASK_STATUSES)),
                    source_path,
                    json.dumps(metadata or {}),
                    now,
                    now,
                ),
            )
        plan = self.get_plan(plan_id)
        if plan is None:  # pragma: no cover - defensive invariant
            raise RuntimeError(f"Failed to read plan '{plan_id}'.")
        return plan

    def get_plan(self, plan_id: str) -> Optional[Dict[str, Any]]:
        """Fetch a plan with decoded JSON fields."""
        with self._store.connection() as connection:
            row = connection.execute(
                "SELECT * FROM plans WHERE id = ?;", (plan_id,)
            ).fetchone()
            return _plan_row(row) if row is not None else None

    def list_plans(self, project: Optional[str] = None) -> List[Dict[str, Any]]:
        """List plans, optionally filtered by project."""
        with self._store.connection() as connection:
            if project:
                rows = connection.execute(
                    "SELECT * FROM plans WHERE project = ? "
                    "ORDER BY updated_at DESC, id ASC;",
                    (project,),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM plans ORDER BY updated_at DESC, id ASC;"
                ).fetchall()
            return [_plan_row(row) for row in rows]

    # -- tasks -----------------------------------------------------------

    def _upsert_task_in_tx(
        self,
        connection: sqlite3.Connection,
        plan_id: str,
        task: Dict[str, Any],
        position: int,
        now: str,
        author: str = "orchestrator",
    ) -> None:
        task_id = str(task["id"]).strip()
        title = str(task.get("title") or task_id).strip() or task_id
        phase = str(task.get("phase") or "backlog").strip()
        status = str(task.get("status") or "pending").strip().lower()
        if status not in TASK_STATUSES:
            status = "pending"
        requirements = [str(item) for item in (task.get("requirements") or [])]
        context = [str(item) for item in (task.get("context") or [])]
        notes = str(task.get("notes") or "")
        extra_metadata = {
            key: value
            for key, value in task.items()
            if key not in _CORE_TASK_KEYS
        }

        existing = connection.execute(
            "SELECT notes FROM tasks WHERE plan_id = ? AND id = ?;",
            (plan_id, task_id),
        ).fetchone()
        previous_notes = str(existing["notes"]) if existing is not None else None

        connection.execute(
            """
            INSERT INTO tasks (
                plan_id, id, position, title, phase, status,
                requirements_json, context_json, notes, metadata_json,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(plan_id, id) DO UPDATE SET
                position = excluded.position,
                title = excluded.title,
                phase = excluded.phase,
                status = excluded.status,
                requirements_json = excluded.requirements_json,
                context_json = excluded.context_json,
                notes = excluded.notes,
                metadata_json = excluded.metadata_json,
                updated_at = excluded.updated_at;
            """,
            (
                plan_id,
                task_id,
                int(position),
                title,
                phase,
                status,
                json.dumps(requirements),
                json.dumps(context),
                notes,
                json.dumps(extra_metadata),
                now,
                now,
            ),
        )

        connection.execute(
            "DELETE FROM task_dependencies WHERE plan_id = ? AND task_id = ?;",
            (plan_id, task_id),
        )
        seen_dependencies: set[str] = set()
        for index, dependency in enumerate(task.get("depends_on") or []):
            dependency_id = str(dependency).strip()
            if not dependency_id or dependency_id in seen_dependencies:
                continue
            seen_dependencies.add(dependency_id)
            connection.execute(
                """
                INSERT INTO task_dependencies (plan_id, task_id, depends_on_id, dep_order)
                VALUES (?, ?, ?, ?);
                """,
                (plan_id, task_id, dependency_id, index),
            )

        if notes.strip() and notes != previous_notes:
            connection.execute(
                """
                INSERT INTO task_notes (
                    plan_id, task_id, author, status_at_note, content, created_at
                ) VALUES (?, ?, ?, ?, ?, ?);
                """,
                (plan_id, task_id, author, status, notes, now),
            )

    def upsert_task(
        self,
        plan_id: str,
        task: Dict[str, Any],
        *,
        position: Optional[int] = None,
        author: str = "orchestrator",
    ) -> Dict[str, Any]:
        """Create or update a task, auto-creating its plan when missing."""
        now = utc_now_iso()
        with self._store.transaction() as connection:
            if (
                connection.execute(
                    "SELECT 1 FROM plans WHERE id = ?;", (plan_id,)
                ).fetchone()
                is None
            ):
                connection.execute(
                    "INSERT INTO plans (id, project, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?);",
                    (plan_id, plan_id, now, now),
                )
            if position is None:
                existing_position = connection.execute(
                    "SELECT position FROM tasks WHERE plan_id = ? AND id = ?;",
                    (plan_id, str(task["id"])),
                ).fetchone()
                if existing_position is not None:
                    effective_position = int(existing_position["position"])
                else:
                    max_row = connection.execute(
                        "SELECT COALESCE(MAX(position), -1) AS max_position "
                        "FROM tasks WHERE plan_id = ?;",
                        (plan_id,),
                    ).fetchone()
                    effective_position = int(max_row["max_position"]) + 1
            else:
                effective_position = max(0, int(position))

            self._upsert_task_in_tx(
                connection,
                plan_id,
                task,
                effective_position,
                now,
                author=author,
            )
            connection.execute(
                "UPDATE plans SET updated_at = ? WHERE id = ?;", (now, plan_id)
            )

        fetched = self.get_task(plan_id, str(task["id"]))
        if fetched is None:  # pragma: no cover - defensive invariant
            raise RuntimeError(f"Failed to read task '{task['id']}'.")
        return fetched

    def update_task(
        self,
        plan_id: str,
        task_id: str,
        *,
        title: Optional[str] = None,
        phase: Optional[str] = None,
        status: Optional[str] = None,
        requirements: Optional[Sequence[str]] = None,
        context: Optional[Sequence[str]] = None,
        depends_on: Optional[Sequence[str]] = None,
        notes: Optional[str] = None,
        position: Optional[int] = None,
        metadata: Optional[Dict[str, Any]] = None,
        author: str = "planning_agent",
    ) -> Optional[Dict[str, Any]]:
        """Partially update a task's fields and optionally reposition it."""
        existing = self.get_task(plan_id, task_id)
        if existing is None:
            return None
        if status is not None and status not in TASK_STATUSES:
            raise ValueError(
                f"Invalid status {status!r}. Expected one of {list(TASK_STATUSES)}."
            )

        merged = dict(existing)
        if title is not None:
            merged["title"] = str(title).strip() or task_id
        if phase is not None:
            merged["phase"] = str(phase).strip() or "backlog"
        if status is not None:
            merged["status"] = status
        if requirements is not None:
            merged["requirements"] = [str(item) for item in requirements]
        if context is not None:
            merged["context"] = [str(item) for item in context]
        if depends_on is not None:
            merged["depends_on"] = [str(item) for item in depends_on]
        if notes is not None:
            merged["notes"] = str(notes)
        if metadata is not None:
            for key, value in metadata.items():
                if key not in _CORE_TASK_KEYS:
                    merged[key] = value

        if position is not None:
            all_tasks = self.list_tasks(plan_id)
            others = [task for task in all_tasks if task["id"] != task_id]
            clamped = max(0, min(int(position), len(others)))
            others.insert(clamped, merged)
            self.replace_plan_tasks(plan_id, others, author=author)
            return self.get_task(plan_id, task_id)

        return self.upsert_task(plan_id, merged, author=author)

    def update_task_status(
        self,
        plan_id: str,
        task_id: str,
        *,
        status: Optional[str] = None,
        notes: Optional[str] = None,
        author: str = "orchestrator",
    ) -> Optional[Dict[str, Any]]:
        """Atomically update task status and/or notes, recording note history."""
        if status is not None and status not in TASK_STATUSES:
            raise ValueError(
                f"Invalid status {status!r}. Expected one of {list(TASK_STATUSES)}."
            )
        now = utc_now_iso()
        with self._store.transaction() as connection:
            row = connection.execute(
                "SELECT status, notes FROM tasks WHERE plan_id = ? AND id = ?;",
                (plan_id, task_id),
            ).fetchone()
            if row is None:
                return None
            next_status = status if status is not None else str(row["status"])
            previous_notes = str(row["notes"])
            next_notes = notes if notes is not None else previous_notes
            connection.execute(
                """
                UPDATE tasks
                SET status = ?, notes = ?, updated_at = ?
                WHERE plan_id = ? AND id = ?;
                """,
                (next_status, next_notes, now, plan_id, task_id),
            )
            if notes is not None and notes.strip() and notes != previous_notes:
                connection.execute(
                    """
                    INSERT INTO task_notes (
                        plan_id, task_id, author, status_at_note, content, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?);
                    """,
                    (plan_id, task_id, author, next_status, notes, now),
                )
            connection.execute(
                "UPDATE plans SET updated_at = ? WHERE id = ?;", (now, plan_id)
            )
        return self.get_task(plan_id, task_id)

    def delete_task(
        self,
        plan_id: str,
        task_id: str,
        *,
        clean_dependencies: bool = True,
    ) -> bool:
        """Delete a task, optionally clean reverse dependencies, and compact positions."""
        now = utc_now_iso()
        with self._store.transaction() as connection:
            cursor = connection.execute(
                "DELETE FROM tasks WHERE plan_id = ? AND id = ?;",
                (plan_id, task_id),
            )
            if cursor.rowcount == 0:
                return False
            if clean_dependencies:
                connection.execute(
                    "DELETE FROM task_dependencies "
                    "WHERE plan_id = ? AND depends_on_id = ?;",
                    (plan_id, task_id),
                )
            remaining = connection.execute(
                "SELECT id FROM tasks WHERE plan_id = ? "
                "ORDER BY position ASC, id ASC;",
                (plan_id,),
            ).fetchall()
            for index, row in enumerate(remaining):
                connection.execute(
                    "UPDATE tasks SET position = ? WHERE plan_id = ? AND id = ?;",
                    (index, plan_id, str(row["id"])),
                )
            connection.execute(
                "UPDATE plans SET updated_at = ? WHERE id = ?;", (now, plan_id)
            )
        return True

    def reorder_tasks(
        self,
        plan_id: str,
        ordered_task_ids: Sequence[str],
        *,
        author: str = "planning_agent",
    ) -> List[Dict[str, Any]]:
        """Place ``ordered_task_ids`` first in sequence, followed by remaining tasks."""
        all_tasks = self.list_tasks(plan_id)
        by_id = {task["id"]: task for task in all_tasks}
        seen: set[str] = set()
        reordered: List[Dict[str, Any]] = []
        for task_id in ordered_task_ids:
            if task_id in by_id and task_id not in seen:
                reordered.append(by_id[task_id])
                seen.add(task_id)
        for task in all_tasks:
            if task["id"] not in seen:
                reordered.append(task)
                seen.add(task["id"])
        return self.replace_plan_tasks(plan_id, reordered, author=author)

    def replace_plan_tasks(
        self,
        plan_id: str,
        tasks: Sequence[Dict[str, Any]],
        *,
        project: Optional[str] = None,
        author: str = "planner",
    ) -> List[Dict[str, Any]]:
        """Atomically synchronize a full ordered task list into SQLite."""
        now = utc_now_iso()
        incoming_ids = {
            str(task["id"]).strip() for task in tasks if task.get("id")
        }
        with self._store.transaction() as connection:
            if (
                connection.execute(
                    "SELECT 1 FROM plans WHERE id = ?;", (plan_id,)
                ).fetchone()
                is None
            ):
                connection.execute(
                    "INSERT INTO plans (id, project, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?);",
                    (plan_id, project or plan_id, now, now),
                )
            existing_rows = connection.execute(
                "SELECT id FROM tasks WHERE plan_id = ?;", (plan_id,)
            ).fetchall()
            for row in existing_rows:
                existing_id = str(row["id"])
                if existing_id not in incoming_ids:
                    connection.execute(
                        "DELETE FROM tasks WHERE plan_id = ? AND id = ?;",
                        (plan_id, existing_id),
                    )
            for position, task in enumerate(tasks):
                self._upsert_task_in_tx(
                    connection, plan_id, task, position, now, author=author
                )
            connection.execute(
                "UPDATE plans SET updated_at = ? WHERE id = ?;", (now, plan_id)
            )
        return self.list_tasks(plan_id)

    # -- queries ---------------------------------------------------------

    def _hydrate(
        self,
        connection: sqlite3.Connection,
        plan_id: str,
        rows: Sequence[sqlite3.Row],
    ) -> List[Dict[str, Any]]:
        if not rows:
            return []
        dependency_rows = connection.execute(
            """
            SELECT task_id, depends_on_id
            FROM task_dependencies
            WHERE plan_id = ?
            ORDER BY task_id ASC, dep_order ASC;
            """,
            (plan_id,),
        ).fetchall()
        dependencies_by_task: Dict[str, List[str]] = {}
        for row in dependency_rows:
            dependencies_by_task.setdefault(str(row["task_id"]), []).append(
                str(row["depends_on_id"])
            )

        hydrated: List[Dict[str, Any]] = []
        for row in rows:
            task_id = str(row["id"])
            extra = json.loads(row["metadata_json"] or "{}")
            task: Dict[str, Any] = dict(extra)
            task.update(
                {
                    "id": task_id,
                    "title": str(row["title"]),
                    "phase": str(row["phase"]),
                    "status": str(row["status"]),
                    "requirements": json.loads(row["requirements_json"] or "[]"),
                    "context": json.loads(row["context_json"] or "[]"),
                    "depends_on": dependencies_by_task.get(task_id, []),
                    "notes": str(row["notes"]),
                    "position": int(row["position"]),
                }
            )
            hydrated.append(task)
        return hydrated

    def get_task(self, plan_id: str, task_id: str) -> Optional[Dict[str, Any]]:
        """Fetch a single task by plan and id."""
        with self._store.connection() as connection:
            row = connection.execute(
                "SELECT * FROM tasks WHERE plan_id = ? AND id = ?;",
                (plan_id, task_id),
            ).fetchone()
            if row is None:
                return None
            return self._hydrate(connection, plan_id, [row])[0]

    def list_tasks(
        self,
        plan_id: str,
        *,
        status: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """List tasks for a plan in position order, optionally filtered by status."""
        with self._store.connection() as connection:
            if status is not None:
                rows = connection.execute(
                    """
                    SELECT * FROM tasks
                    WHERE plan_id = ? AND status = ?
                    ORDER BY position ASC, id ASC;
                    """,
                    (plan_id, status),
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT * FROM tasks
                    WHERE plan_id = ?
                    ORDER BY position ASC, id ASC;
                    """,
                    (plan_id,),
                ).fetchall()
            return self._hydrate(connection, plan_id, rows)

    def get_task_notes_history(
        self, plan_id: str, task_id: str
    ) -> List[Dict[str, Any]]:
        """Return the note history for a task in chronological order."""
        with self._store.connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM task_notes
                WHERE plan_id = ? AND task_id = ?
                ORDER BY id ASC;
                """,
                (plan_id, task_id),
            ).fetchall()
            return [dict(row) for row in rows]

    def get_pending_tasks(
        self, plan_id: str, *, ready_only: bool = False
    ) -> List[Dict[str, Any]]:
        """Return pending tasks annotated with ``ready`` and ``unmet_dependencies``."""
        all_tasks = self.list_tasks(plan_id)
        done_ids = {task["id"] for task in all_tasks if task.get("status") == "done"}
        pending: List[Dict[str, Any]] = []
        for task in all_tasks:
            if task.get("status") != "pending":
                continue
            unmet = [
                dependency
                for dependency in (task.get("depends_on") or [])
                if dependency not in done_ids
            ]
            item = dict(task)
            item["unmet_dependencies"] = unmet
            item["ready"] = len(unmet) == 0
            if ready_only and unmet:
                continue
            pending.append(item)
        return pending

    def execute_sql(
        self,
        sql: str,
        params: Optional[Sequence[Any]] = None,
    ) -> Dict[str, Any]:
        """Execute SQL statement(s) atomically (for explicit debugging use)."""
        cleaned = (sql or "").strip()
        if not cleaned:
            raise ValueError("SQL query must be non-empty.")
        bound_params = tuple(params or ())
        with self._store.transaction() as connection:
            if bound_params:
                cursor = connection.execute(cleaned, bound_params)
                if cursor.description is None:
                    return {
                        "columns": [],
                        "rows": [],
                        "rowcount": cursor.rowcount if cursor.rowcount >= 0 else 0,
                    }
                columns = [column[0] for column in cursor.description]
                rows = [dict(row) for row in cursor.fetchall()]
                return {"columns": columns, "rows": rows, "rowcount": len(rows)}

            statements: List[str] = []
            buffer: List[str] = []
            for character in cleaned:
                buffer.append(character)
                if character == ";":
                    candidate = "".join(buffer)
                    if sqlite3.complete_statement(candidate):
                        statement = candidate.strip()
                        if statement and statement != ";":
                            statements.append(statement)
                        buffer.clear()
            if buffer:
                remainder = "".join(buffer).strip()
                if remainder:
                    statements.append(remainder)
            if not statements:
                statements = [cleaned]

            last_columns: List[str] = []
            last_rows: List[Dict[str, Any]] = []
            total_rowcount = 0
            for statement in statements:
                cursor = connection.execute(statement)
                if cursor.description is not None:
                    last_columns = [column[0] for column in cursor.description]
                    last_rows = [dict(row) for row in cursor.fetchall()]
                    total_rowcount = len(last_rows)
                elif cursor.rowcount and cursor.rowcount > 0:
                    total_rowcount += cursor.rowcount
            return {
                "columns": last_columns,
                "rows": last_rows,
                "rowcount": total_rowcount,
            }


def validate_plan(
    plan_store: PlanStore,
    plan_id: str,
    *,
    expected_order: Optional[Sequence[str]] = None,
    expected_all_ids: Optional[set[str]] = None,
) -> Dict[str, Any]:
    """Validate ordering, unique ids, and dependency integrity for a plan."""
    errors: List[str] = []
    warnings: List[str] = []
    plan = plan_store.get_plan(plan_id)
    if plan is None:
        return {
            "valid": False,
            "errors": [f"Plan '{plan_id}' missing in SQLite."],
            "warnings": [],
        }

    stored_tasks = plan_store.list_tasks(plan_id)
    stored_ids = [task["id"] for task in stored_tasks]
    stored_id_set = set(stored_ids)
    if len(stored_ids) != len(stored_id_set):
        errors.append("Duplicate task IDs detected in stored tasks.")
    if expected_all_ids is not None:
        missing = sorted(expected_all_ids - stored_id_set)
        if missing:
            errors.append(f"Missing expected task IDs: {missing}")
    if expected_order is not None:
        expected_list = list(expected_order)
        expected_set = set(expected_list)
        actual_subsequence = [
            task_id for task_id in stored_ids if task_id in expected_set
        ]
        if actual_subsequence != expected_list:
            errors.append(
                f"Task relative ordering mismatch: expected {expected_list}, "
                f"got {actual_subsequence}"
            )
    for task in stored_tasks:
        task_id = task["id"]
        for dependency in task.get("depends_on") or []:
            if dependency == task_id:
                warnings.append(f"Task '{task_id}' has self-dependency.")
            elif dependency not in stored_id_set:
                warnings.append(
                    f"Task '{task_id}' references missing dependency '{dependency}'."
                )
    return {
        "valid": len(errors) == 0,
        "task_count": len(stored_tasks),
        "errors": errors,
        "warnings": warnings,
    }


def _plan_row(row: sqlite3.Row) -> Dict[str, Any]:
    record = dict(row)
    record["status_values"] = json.loads(record.get("status_values_json") or "[]")
    record["metadata"] = json.loads(record.get("metadata_json") or "{}")
    return record
