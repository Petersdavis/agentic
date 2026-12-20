"""Plan and task persistence repository.

Owns the ``plans``, ``tasks``, ``task_dependencies``, and ``task_notes``
tables. Follows the repository pattern on top of
:class:`storage.sqlite.SqliteStore`: every public method accepts plain
dictionaries and returns plain dictionaries, which keeps this module free of
LLM or transport concerns.

Task identity follows
``docs/decisions/0005-canonical-task-identity-and-child-references.md``: a row
is identified by the surrogate ``tasks.task_pk`` and carries the human-facing
``tasks.task_id`` label, which is unique per plan. Every task-level operation is
scoped by ``plan_id``, so a surrogate can never be reached through another
plan. Task dictionaries expose the surrogate as ``task_pk`` (and its alias
``task_surrogate_id``), the label as ``task_id`` (and its alias ``id``), and the
owning ``plan_id``; ``depends_on`` remains a list of labels.
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any, Dict, Iterable, List, Optional, Sequence

from storage.migrations import utc_now_iso
from storage.schema import TASK_STATUSES
from storage.sqlite import SqliteStore

#: Task dictionary keys that map to ``tasks`` columns rather than to
#: ``metadata_json``.
_CORE_TASK_KEYS = frozenset(
    {
        "id",
        "task_id",
        "task_pk",
        "task_surrogate_id",
        "plan_id",
        "title",
        "phase",
        "status",
        "requirements",
        "context",
        "depends_on",
        "notes",
        "_deferred_depends_on",
    }
)


#: Reserved ``metadata_json`` key holding dependency labels that were declared
#: before the task they name existed. The groomer commits each task as it
#: returns, so a task may reference a dependency that is written later; the
#: labels are materialized into ``task_dependencies`` rows as soon as the target
#: row appears (``docs/decisions/0005-canonical-task-identity-and-child-references.md``
#: keeps dependency rows foreign-keyed, so a row cannot be written early).
_DEFERRED_DEPENDS_ON_KEY = "_deferred_depends_on"


def derive_plan_id(project_name: Optional[str] = None) -> str:
    """Derive a stable slugified plan identifier from a project or plan name."""
    if project_name and str(project_name).strip():
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(project_name).strip())
        slug = slug.strip("-").lower()
        if slug:
            return slug
    return "default"


#: Shape of a plan-scoped task label. Labels are allocated here, never
#: invented by a caller: the groomer used to number its tasks from
#: ``task-001``, so grooming a second feature into a plan overwrote the tasks
#: that already owned those labels.
_TASK_LABEL_RE = re.compile(r"^task-(\d+)$")


def _optional_task_label(task: Dict[str, Any]) -> Optional[str]:
    """Return the task label when the dictionary carries one, else ``None``."""
    label = str(task.get("task_id") or task.get("id") or "").strip()
    return label or None


def _task_label(task: Dict[str, Any]) -> str:
    """Return the human-facing label of an incoming task dictionary."""
    label = _optional_task_label(task)
    if not label:
        raise ValueError("Task dictionary requires a non-empty 'id' or 'task_id'.")
    return label


def _next_task_label(taken: Iterable[str]) -> str:
    """Return the next free ``task-NNN`` label after every label in ``taken``."""
    highest = 0
    for label in taken:
        match = _TASK_LABEL_RE.match(str(label))
        if match:
            highest = max(highest, int(match.group(1)))
    return f"task-{highest + 1:03d}"


def _supplied_surrogate(task: Dict[str, Any]) -> Optional[int]:
    """Return an explicitly supplied surrogate identity, if any."""
    supplied = task.get("task_surrogate_id", task.get("task_pk"))
    if supplied is None or isinstance(supplied, bool):
        return None
    return int(supplied)


class PlanStore:
    """SQLite-backed plan and task repository."""

    def __init__(self, store: SqliteStore) -> None:
        self._store = store
        self._store.sync_builtin_migrations()

    @property
    def store(self) -> SqliteStore:
        return self._store

    # -- label allocation ------------------------------------------------

    def allocate_task_labels(
        self, plan_id: str, count: int, *, reserved: Sequence[str] = ()
    ) -> List[str]:
        """Reserve ``count`` fresh ``task-NNN`` labels for ``plan_id``.

        The label a task gets is the plan registry's decision, not the
        caller's: labels continue after the highest label already in the plan,
        so grooming a second feature into a plan never reuses — and therefore
        never overwrites — a task that is already there.
        """
        wanted = int(count)
        if wanted < 1:
            return []
        with self._store.transaction() as connection:
            rows = connection.execute(
                "SELECT task_id FROM tasks WHERE plan_id = ?;", (plan_id,)
            ).fetchall()
            taken = [str(row["task_id"]) for row in rows]
            taken.extend(str(item) for item in reserved)
            labels: List[str] = []
            for _ in range(wanted):
                label = _next_task_label(taken)
                labels.append(label)
                taken.append(label)
        return labels

    def next_position(self, plan_id: str) -> int:
        """Return the position that appends after every task in ``plan_id``."""
        with self._store.connection() as connection:
            row = connection.execute(
                "SELECT COALESCE(MAX(position), -1) AS max_position "
                "FROM tasks WHERE plan_id = ?;",
                (plan_id,),
            ).fetchone()
        return int(row["max_position"]) + 1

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
        with self._store.transaction() as connection:
            self._upsert_plan_in_tx(
                connection,
                plan_id,
                project=project,
                title=title,
                description=description,
                status_values=status_values,
                source_path=source_path,
                metadata=metadata,
                now=now,
            )
            connection.execute(
                "UPDATE plans SET updated_at = ? WHERE id = ?;", (now, plan_id)
            )
        plan = self.get_plan(plan_id)
        if plan is None:  # pragma: no cover - defensive invariant
            raise RuntimeError(f"Failed to read plan '{plan_id}'.")
        return plan

    def _upsert_plan_in_tx(
        self,
        connection: sqlite3.Connection,
        plan_id: str,
        *,
        project: Optional[str],
        title: str,
        description: str,
        status_values: Optional[Sequence[str]],
        source_path: Optional[str],
        metadata: Optional[Dict[str, Any]],
        now: str,
    ) -> None:
        existing = connection.execute(
            "SELECT project FROM plans WHERE id = ?;", (plan_id,)
        ).fetchone()
        resolved_project = (
            str(project).strip()
            if project and str(project).strip()
            else (
                str(existing["project"])
                if existing is not None
                else str(plan_id).strip()
            )
        )
        self._require_registered_project(connection, resolved_project)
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

    def _require_registered_project(
        self, connection: sqlite3.Connection, project: str
    ) -> None:
        """Fail loudly when ``project`` is not in the projects registry.

        ``plans.project`` is a foreign key to ``projects(id)``
        (``docs/decisions/0007-plans-project-foreign-key.md``); a raw driver
        error would not tell the caller which ids are valid.
        """
        known = [
            str(row["id"])
            for row in connection.execute(
                "SELECT id FROM projects ORDER BY id ASC;"
            ).fetchall()
        ]
        if project in known:
            return
        raise ValueError(
            f"Project '{project}' is not registered; plans.project requires a "
            f"row in projects. Registered projects: {known or 'none'}."
        )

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

    def _task_row(
        self,
        connection: sqlite3.Connection,
        plan_id: str,
        task_identity: Any,
    ) -> Optional[sqlite3.Row]:
        """Resolve a task by label or surrogate, always scoped to ``plan_id``."""
        if isinstance(task_identity, bool):
            raise ValueError("Task identity must be a label or a surrogate id.")
        if isinstance(task_identity, int):
            return connection.execute(
                "SELECT * FROM tasks WHERE plan_id = ? AND task_pk = ?;",
                (plan_id, task_identity),
            ).fetchone()
        label = str(task_identity).strip()
        if not label:
            raise ValueError("Task identity must be a non-empty label or surrogate.")
        return connection.execute(
            "SELECT * FROM tasks WHERE plan_id = ? AND task_id = ?;",
            (plan_id, label),
        ).fetchone()

    def _upsert_task_row_in_tx(
        self,
        connection: sqlite3.Connection,
        plan_id: str,
        task: Dict[str, Any],
        position: int,
        now: str,
        author: str = "orchestrator",
    ) -> int:
        """Write one ``tasks`` row and return its surrogate identity."""
        label = _task_label(task)
        existing = connection.execute(
            "SELECT task_pk, notes FROM tasks WHERE plan_id = ? AND task_id = ?;",
            (plan_id, label),
        ).fetchone()
        existing_pk = int(existing["task_pk"]) if existing is not None else None
        previous_notes = str(existing["notes"]) if existing is not None else None

        supplied_pk = _supplied_surrogate(task)
        if supplied_pk is not None:
            owner = connection.execute(
                "SELECT task_id FROM tasks WHERE plan_id = ? AND task_pk = ?;",
                (plan_id, supplied_pk),
            ).fetchone()
            if owner is None:
                raise ValueError(
                    f"Task surrogate {supplied_pk} does not belong to plan "
                    f"'{plan_id}'."
                )
            if str(owner["task_id"]) != label:
                raise ValueError(
                    f"Task surrogate {supplied_pk} in plan '{plan_id}' is task "
                    f"'{owner['task_id']}', not '{label}'."
                )

        title = str(task.get("title") or label).strip() or label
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

        connection.execute(
            """
            INSERT INTO tasks (
                plan_id, task_id, position, title, phase, status,
                requirements_json, context_json, notes, metadata_json,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(plan_id, task_id) DO UPDATE SET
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
                label,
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
        row = connection.execute(
            "SELECT task_pk FROM tasks WHERE plan_id = ? AND task_id = ?;",
            (plan_id, label),
        ).fetchone()
        if row is None:  # pragma: no cover - defensive invariant
            raise RuntimeError(f"Failed to persist task '{label}'.")
        task_pk = int(row["task_pk"])

        if notes.strip() and notes != previous_notes:
            connection.execute(
                """
                INSERT INTO task_notes (
                    plan_id, task_pk, author, status_at_note, content, created_at
                ) VALUES (?, ?, ?, ?, ?, ?);
                """,
                (plan_id, task_pk, author, status, notes, now),
            )
        return task_pk

    def _sync_task_dependencies_in_tx(
        self,
        connection: sqlite3.Connection,
        plan_id: str,
        task_pk: int,
        label: str,
        depends_on: Optional[Sequence[Any]],
        deferred: Sequence[str] = (),
    ) -> List[str]:
        """Rewrite one task's dependency rows, deferring unknown targets.

        Dependency rows are foreign-keyed to real tasks, so a target that has
        not been written yet (the groomer commits tasks as they return) is kept
        as a deferred label and materialized by
        :meth:`_materialize_deferred_dependencies_in_tx`. Returns the labels
        that could not be resolved.
        """
        connection.execute(
            "DELETE FROM task_dependencies WHERE plan_id = ? AND task_pk = ?;",
            (plan_id, task_pk),
        )
        seen: set[int] = set()
        unresolved: List[str] = []
        order = 0
        for dependency in list(depends_on or []) + list(deferred or []):
            dependency_row = self._task_row(connection, plan_id, dependency)
            if dependency_row is None:
                candidate = str(dependency).strip()
                if candidate and candidate != label and candidate not in unresolved:
                    unresolved.append(candidate)
                continue
            dependency_pk = int(dependency_row["task_pk"])
            if dependency_pk == task_pk:
                raise ValueError(
                    f"Task '{label}' cannot depend on itself."
                )
            if dependency_pk in seen:
                continue
            seen.add(dependency_pk)
            connection.execute(
                """
                INSERT INTO task_dependencies (plan_id, task_pk, depends_on_pk, dep_order)
                VALUES (?, ?, ?, ?);
                """,
                (plan_id, task_pk, dependency_pk, order),
            )
            order += 1
        return unresolved

    def _materialize_deferred_dependencies_in_tx(
        self, connection: sqlite3.Connection, plan_id: str, label: str
    ) -> None:
        """Turn deferred dependency labels that name ``label`` into rows."""
        rows = connection.execute(
            "SELECT task_pk, metadata_json FROM tasks WHERE plan_id = ?;",
            (plan_id,),
        ).fetchall()
        for row in rows:
            metadata = json.loads(row["metadata_json"] or "{}")
            deferred = metadata.get(_DEFERRED_DEPENDS_ON_KEY) or []
            if label not in deferred:
                continue
            task_pk = int(row["task_pk"])
            existing = {
                int(dependency["depends_on_pk"])
                for dependency in connection.execute(
                    "SELECT depends_on_pk FROM task_dependencies "
                    "WHERE plan_id = ? AND task_pk = ?;",
                    (plan_id, task_pk),
                ).fetchall()
            }
            target_pk = int(
                connection.execute(
                    "SELECT task_pk FROM tasks WHERE plan_id = ? AND task_id = ?;",
                    (plan_id, label),
                ).fetchone()["task_pk"]
            )
            remaining = [item for item in deferred if item != label]
            if target_pk == task_pk:
                remaining = [item for item in remaining if item != label]
            elif target_pk not in existing and target_pk != task_pk:
                next_order = connection.execute(
                    "SELECT COALESCE(MAX(dep_order), -1) + 1 AS next_order "
                    "FROM task_dependencies WHERE plan_id = ? AND task_pk = ?;",
                    (plan_id, task_pk),
                ).fetchone()["next_order"]
                connection.execute(
                    """
                    INSERT INTO task_dependencies (plan_id, task_pk, depends_on_pk, dep_order)
                    VALUES (?, ?, ?, ?);
                    """,
                    (plan_id, task_pk, target_pk, int(next_order)),
                )
            if remaining:
                metadata[_DEFERRED_DEPENDS_ON_KEY] = remaining
            else:
                metadata.pop(_DEFERRED_DEPENDS_ON_KEY, None)
            connection.execute(
                "UPDATE tasks SET metadata_json = ? WHERE plan_id = ? AND task_pk = ?;",
                (json.dumps(metadata), plan_id, task_pk),
            )

    def upsert_task(
        self,
        plan_id: str,
        task: Dict[str, Any],
        *,
        position: Optional[int] = None,
        author: str = "orchestrator",
    ) -> Dict[str, Any]:
        """Create or update a task, auto-creating its plan when missing.

        A task dictionary without ``id``/``task_id`` is assigned the next free
        plan label (:meth:`allocate_task_labels`); a labelled one is upserted
        under that label, which is how an existing task is updated.
        """
        now = utc_now_iso()
        label = _optional_task_label(task)
        if label is None:
            label = self.allocate_task_labels(plan_id, 1)[0]
            task = {**task, "id": label}
        with self._store.transaction() as connection:
            self._ensure_plan_exists_in_tx(connection, plan_id, now)
            if position is None:
                existing_position = connection.execute(
                    "SELECT position FROM tasks WHERE plan_id = ? AND task_id = ?;",
                    (plan_id, label),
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

            task_pk = self._upsert_task_row_in_tx(
                connection,
                plan_id,
                task,
                effective_position,
                now,
                author=author,
            )
            deferred = self._sync_task_dependencies_in_tx(
                connection,
                plan_id,
                task_pk,
                label,
                task.get("depends_on"),
                task.get(_DEFERRED_DEPENDS_ON_KEY) or [],
            )
            self._store_deferred_depends_on_in_tx(
                connection, plan_id, task_pk, deferred
            )
            self._materialize_deferred_dependencies_in_tx(connection, plan_id, label)
            connection.execute(
                "UPDATE plans SET updated_at = ? WHERE id = ?;", (now, plan_id)
            )

        fetched = self.get_task(plan_id, task_pk)
        if fetched is None:  # pragma: no cover - defensive invariant
            raise RuntimeError(f"Failed to read task '{task['id']}'.")
        return fetched

    def _store_deferred_depends_on_in_tx(
        self,
        connection: sqlite3.Connection,
        plan_id: str,
        task_pk: int,
        deferred: Sequence[str],
    ) -> None:
        """Persist (or clear) the deferred dependency labels of one task."""
        row = connection.execute(
            "SELECT metadata_json FROM tasks WHERE plan_id = ? AND task_pk = ?;",
            (plan_id, task_pk),
        ).fetchone()
        if row is None:  # pragma: no cover - defensive invariant
            return
        metadata = json.loads(row["metadata_json"] or "{}")
        if deferred:
            metadata[_DEFERRED_DEPENDS_ON_KEY] = list(deferred)
        else:
            metadata.pop(_DEFERRED_DEPENDS_ON_KEY, None)
        connection.execute(
            "UPDATE tasks SET metadata_json = ? WHERE plan_id = ? AND task_pk = ?;",
            (json.dumps(metadata), plan_id, task_pk),
        )

    def _ensure_plan_exists_in_tx(
        self, connection: sqlite3.Connection, plan_id: str, now: str
    ) -> None:
        """Create the owning plan row when a task write needs it."""
        if (
            connection.execute(
                "SELECT 1 FROM plans WHERE id = ?;", (plan_id,)
            ).fetchone()
            is not None
        ):
            return
        self._upsert_plan_in_tx(
            connection,
            plan_id,
            project=None,
            title="",
            description="",
            status_values=None,
            source_path=None,
            metadata=None,
            now=now,
        )

    def update_task(
        self,
        plan_id: str,
        task_id: Any,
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
        """Partially update a task's fields and optionally reposition it.

        ``task_id`` may be the plan-scoped label or the surrogate identity; both
        resolve inside ``plan_id`` only.
        """
        with self._store.connection() as connection:
            row = self._task_row(connection, plan_id, task_id)
            if row is None:
                return None
            existing_pk = int(row["task_pk"])
        existing = self.get_task(plan_id, existing_pk)
        if existing is None:  # pragma: no cover - defensive invariant
            return None
        if status is not None and status not in TASK_STATUSES:
            raise ValueError(
                f"Invalid status {status!r}. Expected one of {list(TASK_STATUSES)}."
            )

        merged = dict(existing)
        if title is not None:
            merged["title"] = str(title).strip() or str(existing["task_id"])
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
            others = [
                task for task in all_tasks if task["task_pk"] != existing_pk
            ]
            clamped = max(0, min(int(position), len(others)))
            others.insert(clamped, merged)
            self.replace_plan_tasks(plan_id, others, author=author)
            return self.get_task(plan_id, existing_pk)

        return self.upsert_task(plan_id, merged, author=author)

    def update_task_status(
        self,
        plan_id: str,
        task_id: Any,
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
            row = self._task_row(connection, plan_id, task_id)
            if row is None:
                return None
            task_pk = int(row["task_pk"])
            next_status = status if status is not None else str(row["status"])
            previous_notes = str(row["notes"])
            next_notes = notes if notes is not None else previous_notes
            connection.execute(
                """
                UPDATE tasks
                SET status = ?, notes = ?, updated_at = ?
                WHERE plan_id = ? AND task_pk = ?;
                """,
                (next_status, next_notes, now, plan_id, task_pk),
            )
            if notes is not None and notes.strip() and notes != previous_notes:
                connection.execute(
                    """
                    INSERT INTO task_notes (
                        plan_id, task_pk, author, status_at_note, content, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?);
                    """,
                    (plan_id, task_pk, author, next_status, notes, now),
                )
            connection.execute(
                "UPDATE plans SET updated_at = ? WHERE id = ?;", (now, plan_id)
            )
        return self.get_task(plan_id, task_pk)

    def delete_task(
        self,
        plan_id: str,
        task_id: Any,
        *,
        clean_dependencies: bool = True,
    ) -> bool:
        """Delete a task, clean its child rows, and compact positions."""
        now = utc_now_iso()
        with self._store.transaction() as connection:
            row = self._task_row(connection, plan_id, task_id)
            if row is None:
                return False
            task_pk = int(row["task_pk"])
            connection.execute(
                "DELETE FROM tasks WHERE plan_id = ? AND task_pk = ?;",
                (plan_id, task_pk),
            )
            if clean_dependencies:
                connection.execute(
                    "DELETE FROM task_dependencies WHERE plan_id = ? "
                    "AND (task_pk = ? OR depends_on_pk = ?);",
                    (plan_id, task_pk, task_pk),
                )
                connection.execute(
                    "DELETE FROM task_notes WHERE plan_id = ? AND task_pk = ?;",
                    (plan_id, task_pk),
                )
            remaining = connection.execute(
                "SELECT task_pk FROM tasks WHERE plan_id = ? "
                "ORDER BY position ASC, task_id ASC;",
                (plan_id,),
            ).fetchall()
            for index, remaining_row in enumerate(remaining):
                connection.execute(
                    "UPDATE tasks SET position = ? WHERE plan_id = ? AND task_pk = ?;",
                    (index, plan_id, int(remaining_row["task_pk"])),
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
        by_label = {str(task["task_id"]): task for task in all_tasks}
        seen: set[int] = set()
        reordered: List[Dict[str, Any]] = []
        for task_id in ordered_task_ids:
            task = by_label.get(str(task_id))
            if task is not None and task["task_pk"] not in seen:
                reordered.append(task)
                seen.add(int(task["task_pk"]))
        for task in all_tasks:
            if task["task_pk"] not in seen:
                reordered.append(task)
                seen.add(int(task["task_pk"]))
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
        incoming_labels = {_task_label(task) for task in tasks}
        with self._store.transaction() as connection:
            if (
                connection.execute(
                    "SELECT 1 FROM plans WHERE id = ?;", (plan_id,)
                ).fetchone()
                is None
            ):
                self._upsert_plan_in_tx(
                    connection,
                    plan_id,
                    project=project or plan_id,
                    title="",
                    description="",
                    status_values=None,
                    source_path=None,
                    metadata=None,
                    now=now,
                )
            existing_rows = connection.execute(
                "SELECT task_pk, task_id FROM tasks WHERE plan_id = ?;", (plan_id,)
            ).fetchall()
            for row in existing_rows:
                if str(row["task_id"]) not in incoming_labels:
                    connection.execute(
                        "DELETE FROM tasks WHERE plan_id = ? AND task_pk = ?;",
                        (plan_id, int(row["task_pk"])),
                    )
            task_pks: List[int] = []
            for position, task in enumerate(tasks):
                task_pks.append(
                    self._upsert_task_row_in_tx(
                        connection,
                        plan_id,
                        task,
                        position,
                        now,
                        author=author,
                    )
                )
            for task_pk, task in zip(task_pks, tasks):
                label = _task_label(task)
                deferred = self._sync_task_dependencies_in_tx(
                    connection,
                    plan_id,
                    task_pk,
                    label,
                    task.get("depends_on"),
                    task.get(_DEFERRED_DEPENDS_ON_KEY) or [],
                )
                self._store_deferred_depends_on_in_tx(
                    connection, plan_id, task_pk, deferred
                )
            for task in tasks:
                self._materialize_deferred_dependencies_in_tx(
                    connection, plan_id, _task_label(task)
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
            SELECT d.task_pk AS task_pk, dep.task_id AS depends_on_label
            FROM task_dependencies d
            JOIN tasks dep
              ON dep.plan_id = d.plan_id AND dep.task_pk = d.depends_on_pk
            WHERE d.plan_id = ?
            ORDER BY d.task_pk ASC, d.dep_order ASC;
            """,
            (plan_id,),
        ).fetchall()
        dependencies_by_task_pk: Dict[int, List[str]] = {}
        for row in dependency_rows:
            dependencies_by_task_pk.setdefault(int(row["task_pk"]), []).append(
                str(row["depends_on_label"])
            )

        hydrated: List[Dict[str, Any]] = []
        for row in rows:
            task_pk = int(row["task_pk"])
            label = str(row["task_id"])
            extra = json.loads(row["metadata_json"] or "{}")
            deferred = list(extra.pop(_DEFERRED_DEPENDS_ON_KEY, []) or [])
            task: Dict[str, Any] = dict(extra)
            task.update(
                {
                    "id": label,
                    "task_id": label,
                    "task_pk": task_pk,
                    "task_surrogate_id": task_pk,
                    "plan_id": str(row["plan_id"]),
                    "title": str(row["title"]),
                    "phase": str(row["phase"]),
                    "status": str(row["status"]),
                    "position": int(row["position"]),
                    "requirements": json.loads(row["requirements_json"] or "[]"),
                    "context": json.loads(row["context_json"] or "[]"),
                    "depends_on": dependencies_by_task_pk.get(task_pk, []) + deferred,
                    "notes": str(row["notes"]),
                }
            )
            hydrated.append(task)
        return hydrated

    def get_task(self, plan_id: str, task_id: Any) -> Optional[Dict[str, Any]]:
        """Fetch a single task by plan-scoped label or surrogate identity."""
        with self._store.connection() as connection:
            row = self._task_row(connection, plan_id, task_id)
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
                    ORDER BY position ASC, task_id ASC;
                    """,
                    (plan_id, status),
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT * FROM tasks
                    WHERE plan_id = ?
                    ORDER BY position ASC, task_id ASC;
                    """,
                    (plan_id,),
                ).fetchall()
            return self._hydrate(connection, plan_id, rows)

    def get_task_notes_history(
        self, plan_id: str, task_id: Any
    ) -> List[Dict[str, Any]]:
        """Return the note history for a task in chronological order."""
        with self._store.connection() as connection:
            row = self._task_row(connection, plan_id, task_id)
            if row is None:
                return []
            rows = connection.execute(
                """
                SELECT id, plan_id, task_pk, author, status_at_note, content, created_at
                FROM task_notes
                WHERE plan_id = ? AND task_pk = ?
                ORDER BY id ASC;
                """,
                (plan_id, int(row["task_pk"])),
            ).fetchall()
            label = str(row["task_id"])
            return [{**dict(note_row), "task_id": label} for note_row in rows]

    def get_pending_tasks(
        self, plan_id: str, *, ready_only: bool = False
    ) -> List[Dict[str, Any]]:
        """Return pending tasks annotated with ``ready`` and ``unmet_dependencies``."""
        all_tasks = self.list_tasks(plan_id)
        done_pks = {
            int(task["task_pk"])
            for task in all_tasks
            if task.get("status") == "done"
        }
        label_by_pk = {int(task["task_pk"]): task["task_id"] for task in all_tasks}
        done_labels = {label_by_pk[task_pk] for task_pk in done_pks}
        pending: List[Dict[str, Any]] = []
        for task in all_tasks:
            if task.get("status") != "pending":
                continue
            unmet = [
                dependency
                for dependency in (task.get("depends_on") or [])
                if dependency not in done_labels
            ]
            item = dict(task)
            item["unmet_dependencies"] = unmet
            item["ready"] = len(unmet) == 0
            if ready_only and unmet:
                continue
            pending.append(item)
        return pending

    # -- derived plan completion -----------------------------------------

    def plan_completion(self, plan_id: str) -> Dict[str, Any]:
        """Return the derived completion summary for ``plan_id``.

        Completion is derived, never stored
        (``docs/decisions/0006-plan-completion-and-plan-scoped-artifact-names.md``):
        the ``plan_completion`` view supplies the totals and ``is_complete``,
        and ``status_counts`` is grouped by the surrogate task identity so
        non-canonical status values are preserved rather than dropped.
        """
        with self._store.connection() as connection:
            row = connection.execute(
                "SELECT * FROM plan_completion WHERE plan_id = ?;", (plan_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Plan '{plan_id}' is not known.")
            status_rows = connection.execute(
                """
                SELECT status, COUNT(*) AS status_count
                FROM tasks
                WHERE plan_id = ?
                GROUP BY status
                ORDER BY status ASC;
                """,
                (plan_id,),
            ).fetchall()
        status_counts: Dict[str, int] = {status: 0 for status in TASK_STATUSES}
        for status_row in status_rows:
            status_counts[str(status_row["status"])] = int(status_row["status_count"])
        return {
            "plan_id": str(row["plan_id"]),
            "total_tasks": int(row["task_count"]),
            "status_counts": status_counts,
            "is_complete": bool(row["is_complete"]),
        }

    def unfinished_plans(self) -> List[Dict[str, Any]]:
        """Return completion summaries for plans that are not complete."""
        with self._store.connection() as connection:
            rows = connection.execute(
                "SELECT plan_id FROM plan_completion "
                "WHERE is_complete = 0 ORDER BY plan_id ASC;"
            ).fetchall()
            plan_ids = [str(row["plan_id"]) for row in rows]
        return [self.plan_completion(plan_id) for plan_id in plan_ids]

    # -- integrity reporting ---------------------------------------------

    def _orphaned_task_dependency_rows(self, plan_id: str) -> List[Dict[str, Any]]:
        """Return dependency rows whose task or dependency row is missing."""
        with self._store.connection() as connection:
            rows = connection.execute(
                """
                SELECT d.plan_id, d.task_pk, d.depends_on_pk, d.dep_order
                FROM task_dependencies d
                WHERE d.plan_id = ?
                  AND (
                    NOT EXISTS (
                        SELECT 1 FROM tasks t
                        WHERE t.plan_id = d.plan_id AND t.task_pk = d.task_pk
                    )
                    OR NOT EXISTS (
                        SELECT 1 FROM tasks t
                        WHERE t.plan_id = d.plan_id AND t.task_pk = d.depends_on_pk
                    )
                  )
                ORDER BY d.task_pk ASC, d.dep_order ASC;
                """,
                (plan_id,),
            ).fetchall()
            return [dict(row) for row in rows]

    def _orphaned_task_note_rows(self, plan_id: str) -> List[Dict[str, Any]]:
        """Return note rows whose task is missing."""
        with self._store.connection() as connection:
            rows = connection.execute(
                """
                SELECT n.id, n.plan_id, n.task_pk, n.author, n.created_at
                FROM task_notes n
                WHERE n.plan_id = ?
                  AND NOT EXISTS (
                    SELECT 1 FROM tasks t
                    WHERE t.plan_id = n.plan_id AND t.task_pk = n.task_pk
                  )
                ORDER BY n.id ASC;
                """,
                (plan_id,),
            ).fetchall()
            return [dict(row) for row in rows]

    def _plans_missing_projects(self) -> List[Dict[str, Any]]:
        """Return plans whose ``project`` is not in the projects registry."""
        with self._store.connection() as connection:
            rows = connection.execute(
                """
                SELECT p.id AS plan_id, p.project
                FROM plans p
                WHERE NOT EXISTS (
                    SELECT 1 FROM projects WHERE projects.id = p.project
                )
                ORDER BY p.id ASC;
                """
            ).fetchall()
            return [dict(row) for row in rows]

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
    """Validate ordering, unique ids, and dependency integrity for a plan.

    Integrity findings are reported as row collections: child rows whose parent
    task is missing (``orphaned_task_dependencies``, ``orphaned_task_notes``)
    and plans whose ``project`` is not in the projects registry
    (``plans_missing_projects``).
    """
    errors: List[str] = []
    warnings: List[str] = []
    plan = plan_store.get_plan(plan_id)
    if plan is None:
        return {
            "valid": False,
            "errors": [f"Plan '{plan_id}' missing in SQLite."],
            "warnings": [],
            "orphaned_task_dependencies": [],
            "orphaned_task_notes": [],
            "plans_missing_projects": [],
        }

    stored_tasks = plan_store.list_tasks(plan_id)
    stored_ids = [str(task["task_id"]) for task in stored_tasks]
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
        task_id = str(task["task_id"])
        for dependency in task.get("depends_on") or []:
            if dependency == task_id:
                warnings.append(f"Task '{task_id}' has self-dependency.")
            elif dependency not in stored_id_set:
                warnings.append(
                    f"Task '{task_id}' references missing dependency '{dependency}'."
                )

    orphaned_task_dependencies = plan_store._orphaned_task_dependency_rows(plan_id)
    orphaned_task_notes = plan_store._orphaned_task_note_rows(plan_id)
    plans_missing_projects = plan_store._plans_missing_projects()
    if orphaned_task_dependencies:
        errors.append(
            f"{len(orphaned_task_dependencies)} task_dependencies row(s) reference "
            "a missing task."
        )
    if orphaned_task_notes:
        errors.append(
            f"{len(orphaned_task_notes)} task_notes row(s) reference a missing task."
        )
    if plans_missing_projects:
        errors.append(
            f"{len(plans_missing_projects)} plan(s) reference a missing project."
        )
    return {
        "valid": len(errors) == 0,
        "task_count": len(stored_tasks),
        "errors": errors,
        "warnings": warnings,
        "orphaned_task_dependencies": orphaned_task_dependencies,
        "orphaned_task_notes": orphaned_task_notes,
        "plans_missing_projects": plans_missing_projects,
    }


def _plan_row(row: Any) -> Dict[str, Any]:
    record = dict(row)
    record["status_values"] = json.loads(record.get("status_values_json") or "[]")
    record["metadata"] = json.loads(record.get("metadata_json") or "{}")
    return record
