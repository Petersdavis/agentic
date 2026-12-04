"""Unified SQLite plan and task store built on `OrchestratorStore`.

Manages the canonical SQLite plan schema (`plans`, `tasks`, `task_dependencies`,
`task_notes`) with atomic transactions, rich task manipulation, validation,
and direct SQL execution helpers for interactive planning agents.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from store import OrchestratorStore, bootstrap_store, utc_now_iso


STANDARD_STATUS_VALUES = ["pending", "in_progress", "blocked", "review", "done"]
_CORE_TASK_KEYS = frozenset(
    {"id", "title", "phase", "status", "requirements", "context", "depends_on", "notes"}
)


def derive_plan_id(project_name: Optional[str] = None) -> str:
    """Derive a stable slugified plan identifier from a project or plan name."""
    if project_name and str(project_name).strip():
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(project_name).strip()).strip("-").lower()
        if slug:
            return slug
    return "default"


class PlanStore:
    """SQLite-backed plan and task repository built on `OrchestratorStore`."""

    def __init__(
        self,
        store: Optional[OrchestratorStore] = None,
        db_path: Optional[str | Path] = None,
        repo_root: Optional[str | Path] = None,
    ) -> None:
        self.store = store or bootstrap_store(db_path=db_path, repo_root=repo_root)
        self.store.sync_builtin_migrations()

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
        now = utc_now_iso()
        proj = (project or plan_id).strip() or "default"
        statuses_json = json.dumps(list(status_values or STANDARD_STATUS_VALUES))
        meta_json = json.dumps(metadata or {})

        with self.store.transaction() as conn:
            conn.execute(
                """
                INSERT INTO plans (
                    id, project, title, description, status_values_json,
                    source_path, metadata_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    project = excluded.project,
                    title = CASE WHEN excluded.title != '' THEN excluded.title ELSE plans.title END,
                    description = CASE WHEN excluded.description != '' THEN excluded.description ELSE plans.description END,
                    status_values_json = excluded.status_values_json,
                    source_path = COALESCE(excluded.source_path, plans.source_path),
                    metadata_json = excluded.metadata_json,
                    updated_at = excluded.updated_at;
                """,
                (plan_id, proj, title, description, statuses_json, source_path, meta_json, now, now),
            )
        plan = self.get_plan(plan_id)
        assert plan is not None
        return plan

    def get_plan(self, plan_id: str) -> Optional[Dict[str, Any]]:
        with self.store.connection() as conn:
            row = conn.execute("SELECT * FROM plans WHERE id = ?;", (plan_id,)).fetchone()
            if row is None:
                return None
            rec = dict(row)
            rec["status_values"] = json.loads(rec.get("status_values_json") or "[]")
            rec["metadata"] = json.loads(rec.get("metadata_json") or "{}")
            return rec

    def list_plans(self, project: Optional[str] = None) -> List[Dict[str, Any]]:
        with self.store.connection() as conn:
            if project:
                rows = conn.execute(
                    "SELECT * FROM plans WHERE project = ? ORDER BY updated_at DESC, id ASC;",
                    (project,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM plans ORDER BY updated_at DESC, id ASC;"
                ).fetchall()
            out: List[Dict[str, Any]] = []
            for r in rows:
                rec = dict(r)
                rec["status_values"] = json.loads(rec.get("status_values_json") or "[]")
                rec["metadata"] = json.loads(rec.get("metadata_json") or "{}")
                out.append(rec)
            return out

    def _upsert_task_in_tx(
        self,
        conn: sqlite3.Connection,
        plan_id: str,
        task: Dict[str, Any],
        position: int,
        now: str,
        author: str = "orchestrator",
    ) -> None:
        tid = str(task["id"]).strip()
        title = str(task.get("title") or tid).strip() or tid
        phase = str(task.get("phase") or "backlog").strip()
        raw_status = str(task.get("status") or "pending").strip().lower()
        status = raw_status if raw_status in STANDARD_STATUS_VALUES else "pending"
        reqs = [str(r) for r in (task.get("requirements") or [])]
        ctx = [str(c) for c in (task.get("context") or [])]
        notes = str(task.get("notes") or "")
        extra_meta = {k: v for k, v in task.items() if k not in _CORE_TASK_KEYS}

        existing = conn.execute(
            "SELECT notes FROM tasks WHERE plan_id = ? AND id = ?;",
            (plan_id, tid),
        ).fetchone()
        prev_notes = str(existing["notes"]) if existing is not None else None

        conn.execute(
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
                tid,
                int(position),
                title,
                phase,
                status,
                json.dumps(reqs),
                json.dumps(ctx),
                notes,
                json.dumps(extra_meta),
                now,
                now,
            ),
        )

        # Replace dependency edges preserving exact order
        conn.execute(
            "DELETE FROM task_dependencies WHERE plan_id = ? AND task_id = ?;",
            (plan_id, tid),
        )
        seen_deps: set[str] = set()
        for idx, dep in enumerate(task.get("depends_on") or []):
            dep_id = str(dep).strip()
            if not dep_id or dep_id in seen_deps:
                continue
            seen_deps.add(dep_id)
            conn.execute(
                """
                INSERT INTO task_dependencies (plan_id, task_id, depends_on_id, dep_order)
                VALUES (?, ?, ?, ?);
                """,
                (plan_id, tid, dep_id, idx),
            )

        # Append note history whenever non-empty notes are newly introduced or changed
        if notes.strip() and notes != prev_notes:
            conn.execute(
                """
                INSERT INTO task_notes (plan_id, task_id, author, status_at_note, content, created_at)
                VALUES (?, ?, ?, ?, ?, ?);
                """,
                (plan_id, tid, author, status, notes, now),
            )

    def upsert_task(
        self,
        plan_id: str,
        task: Dict[str, Any],
        *,
        position: Optional[int] = None,
        author: str = "orchestrator",
    ) -> Dict[str, Any]:
        now = utc_now_iso()
        with self.store.transaction() as conn:
            if conn.execute("SELECT 1 FROM plans WHERE id = ?;", (plan_id,)).fetchone() is None:
                conn.execute(
                    """
                    INSERT INTO plans (id, project, created_at, updated_at)
                    VALUES (?, ?, ?, ?);
                    """,
                    (plan_id, plan_id, now, now),
                )
            if position is None:
                existing_pos = conn.execute(
                    "SELECT position FROM tasks WHERE plan_id = ? AND id = ?;",
                    (plan_id, str(task["id"])),
                ).fetchone()
                if existing_pos is not None:
                    eff_pos = int(existing_pos["position"])
                else:
                    max_row = conn.execute(
                        "SELECT COALESCE(MAX(position), -1) AS max_pos FROM tasks WHERE plan_id = ?;",
                        (plan_id,),
                    ).fetchone()
                    eff_pos = int(max_row["max_pos"]) + 1
            else:
                eff_pos = max(0, int(position))

            self._upsert_task_in_tx(conn, plan_id, task, eff_pos, now, author=author)
            conn.execute("UPDATE plans SET updated_at = ? WHERE id = ?;", (now, plan_id))

        fetched = self.get_task(plan_id, str(task["id"]))
        assert fetched is not None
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
        """Partially update an existing task's fields and optionally reposition it."""
        existing = self.get_task(plan_id, task_id)
        if existing is None:
            return None

        if status is not None and status not in STANDARD_STATUS_VALUES:
            raise ValueError(
                f"Invalid status {status!r}. Expected one of {STANDARD_STATUS_VALUES}."
            )

        merged = dict(existing)
        if title is not None:
            merged["title"] = str(title).strip() or task_id
        if phase is not None:
            merged["phase"] = str(phase).strip() or "backlog"
        if status is not None:
            merged["status"] = status
        if requirements is not None:
            merged["requirements"] = [str(r) for r in requirements]
        if context is not None:
            merged["context"] = [str(c) for c in context]
        if depends_on is not None:
            merged["depends_on"] = [str(d) for d in depends_on]
        if notes is not None:
            merged["notes"] = str(notes)
        if metadata is not None:
            for k, v in metadata.items():
                if k not in _CORE_TASK_KEYS:
                    merged[k] = v

        if position is not None:
            all_tasks = self.list_tasks(plan_id)
            others = [t for t in all_tasks if t["id"] != task_id]
            clamped = max(0, min(int(position), len(others)))
            others.insert(clamped, merged)
            self.replace_plan_tasks(plan_id, others, author=author)
            return self.get_task(plan_id, task_id)

        return self.upsert_task(plan_id, merged, author=author)

    def delete_task(
        self,
        plan_id: str,
        task_id: str,
        *,
        clean_dependencies: bool = True,
    ) -> bool:
        """Delete a task from SQLite, optionally clean reverse dependencies, and compact positions."""
        now = utc_now_iso()
        with self.store.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM tasks WHERE plan_id = ? AND id = ?;",
                (plan_id, task_id),
            )
            if cur.rowcount == 0:
                return False
            if clean_dependencies:
                conn.execute(
                    "DELETE FROM task_dependencies WHERE plan_id = ? AND depends_on_id = ?;",
                    (plan_id, task_id),
                )
            remaining = conn.execute(
                "SELECT id FROM tasks WHERE plan_id = ? ORDER BY position ASC, id ASC;",
                (plan_id,),
            ).fetchall()
            for idx, r in enumerate(remaining):
                conn.execute(
                    "UPDATE tasks SET position = ? WHERE plan_id = ? AND id = ?;",
                    (idx, plan_id, str(r["id"])),
                )
            conn.execute("UPDATE plans SET updated_at = ? WHERE id = ?;", (now, plan_id))
        return True

    def reorder_tasks(
        self,
        plan_id: str,
        ordered_task_ids: Sequence[str],
        *,
        author: str = "planning_agent",
    ) -> List[Dict[str, Any]]:
        """Place `ordered_task_ids` first in exact sequence followed by any remaining tasks."""
        all_tasks = self.list_tasks(plan_id)
        by_id = {t["id"]: t for t in all_tasks}
        seen: set[str] = set()
        reordered: List[Dict[str, Any]] = []
        for tid in ordered_task_ids:
            if tid in by_id and tid not in seen:
                reordered.append(by_id[tid])
                seen.add(tid)
        for t in all_tasks:
            if t["id"] not in seen:
                reordered.append(t)
                seen.add(t["id"])
        return self.replace_plan_tasks(plan_id, reordered, author=author)

    def replace_plan_tasks(
        self,
        plan_id: str,
        tasks: Sequence[Dict[str, Any]],
        *,
        project: Optional[str] = None,
        author: str = "planner",
    ) -> List[Dict[str, Any]]:
        """Atomically synchronize a full ordered task list into `tasks` and `task_dependencies`."""
        now = utc_now_iso()
        incoming_ids = {str(t["id"]).strip() for t in tasks if t.get("id")}

        with self.store.transaction() as conn:
            if conn.execute("SELECT 1 FROM plans WHERE id = ?;", (plan_id,)).fetchone() is None:
                conn.execute(
                    """
                    INSERT INTO plans (id, project, created_at, updated_at)
                    VALUES (?, ?, ?, ?);
                    """,
                    (plan_id, project or plan_id, now, now),
                )

            existing_rows = conn.execute(
                "SELECT id FROM tasks WHERE plan_id = ?;", (plan_id,)
            ).fetchall()
            for r in existing_rows:
                eid = str(r["id"])
                if eid not in incoming_ids:
                    conn.execute(
                        "DELETE FROM tasks WHERE plan_id = ? AND id = ?;",
                        (plan_id, eid),
                    )

            for pos, task in enumerate(tasks):
                self._upsert_task_in_tx(conn, plan_id, task, pos, now, author=author)

            conn.execute(
                "UPDATE plans SET updated_at = ? WHERE id = ?;",
                (now, plan_id),
            )

        return self.list_tasks(plan_id)

    def update_task_status_and_notes(
        self,
        plan_id: str,
        task_id: str,
        *,
        status: Optional[str] = None,
        notes: Optional[str] = None,
        author: str = "orchestrator",
    ) -> Optional[Dict[str, Any]]:
        """Atomically update task status and/or notes and record note history."""
        if status is not None and status not in STANDARD_STATUS_VALUES:
            raise ValueError(
                f"Invalid status {status!r}. Expected one of {STANDARD_STATUS_VALUES}."
            )
        now = utc_now_iso()
        with self.store.transaction() as conn:
            row = conn.execute(
                "SELECT status, notes FROM tasks WHERE plan_id = ? AND id = ?;",
                (plan_id, task_id),
            ).fetchone()
            if row is None:
                return None

            next_status = status if status is not None else str(row["status"])
            prev_notes = str(row["notes"])
            next_notes = notes if notes is not None else prev_notes

            conn.execute(
                """
                UPDATE tasks
                SET status = ?, notes = ?, updated_at = ?
                WHERE plan_id = ? AND id = ?;
                """,
                (next_status, next_notes, now, plan_id, task_id),
            )
            if notes is not None and notes.strip() and notes != prev_notes:
                conn.execute(
                    """
                    INSERT INTO task_notes (plan_id, task_id, author, status_at_note, content, created_at)
                    VALUES (?, ?, ?, ?, ?, ?);
                    """,
                    (plan_id, task_id, author, next_status, notes, now),
                )
            conn.execute("UPDATE plans SET updated_at = ? WHERE id = ?;", (now, plan_id))

        return self.get_task(plan_id, task_id)

    def _hydrate_tasks(
        self, conn: sqlite3.Connection, plan_id: str, rows: Sequence[sqlite3.Row]
    ) -> List[Dict[str, Any]]:
        if not rows:
            return []
        dep_rows = conn.execute(
            """
            SELECT task_id, depends_on_id
            FROM task_dependencies
            WHERE plan_id = ?
            ORDER BY task_id ASC, dep_order ASC;
            """,
            (plan_id,),
        ).fetchall()
        deps_by_task: Dict[str, List[str]] = {}
        for dr in dep_rows:
            deps_by_task.setdefault(str(dr["task_id"]), []).append(str(dr["depends_on_id"]))

        hydrated: List[Dict[str, Any]] = []
        for row in rows:
            tid = str(row["id"])
            extra = json.loads(row["metadata_json"] or "{}")
            task_obj: Dict[str, Any] = dict(extra)
            task_obj.update(
                {
                    "id": tid,
                    "title": str(row["title"]),
                    "phase": str(row["phase"]),
                    "status": str(row["status"]),
                    "requirements": json.loads(row["requirements_json"] or "[]"),
                    "context": json.loads(row["context_json"] or "[]"),
                    "depends_on": deps_by_task.get(tid, []),
                    "notes": str(row["notes"]),
                    "position": int(row["position"]),
                }
            )
            hydrated.append(task_obj)
        return hydrated

    def get_task(self, plan_id: str, task_id: str) -> Optional[Dict[str, Any]]:
        with self.store.connection() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE plan_id = ? AND id = ?;",
                (plan_id, task_id),
            ).fetchone()
            if row is None:
                return None
            return self._hydrate_tasks(conn, plan_id, [row])[0]

    def list_tasks(
        self,
        plan_id: str,
        *,
        status: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        with self.store.connection() as conn:
            if status is not None:
                rows = conn.execute(
                    """
                    SELECT * FROM tasks
                    WHERE plan_id = ? AND status = ?
                    ORDER BY position ASC, id ASC;
                    """,
                    (plan_id, status),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM tasks
                    WHERE plan_id = ?
                    ORDER BY position ASC, id ASC;
                    """,
                    (plan_id,),
                ).fetchall()
            return self._hydrate_tasks(conn, plan_id, rows)

    def get_task_notes_history(self, plan_id: str, task_id: str) -> List[Dict[str, Any]]:
        with self.store.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM task_notes
                WHERE plan_id = ? AND task_id = ?
                ORDER BY id ASC;
                """,
                (plan_id, task_id),
            ).fetchall()
            return [dict(r) for r in rows]

    def export_to_dict(self, plan_id: str) -> Dict[str, Any]:
        """Return an in-memory dictionary view of a plan and its ordered tasks."""
        plan = self.get_plan(plan_id)
        if plan is None:
            raise KeyError(f"Plan '{plan_id}' does not exist in SQLite store.")
        tasks = self.list_tasks(plan_id)
        payload: Dict[str, Any] = {
            "project": plan["project"],
        }
        if plan.get("description"):
            payload["description"] = plan["description"]
        payload["status_values"] = plan.get("status_values") or list(STANDARD_STATUS_VALUES)
        for k, v in (plan.get("metadata") or {}).items():
            if k not in payload and k != "tasks":
                payload[k] = v
        payload["tasks"] = tasks
        return payload

    def execute_sql(
        self,
        sql: str,
        params: Optional[Sequence[Any]] = None,
    ) -> Dict[str, Any]:
        """Execute SQL statement(s) atomically against the SQLite database."""
        cleaned = (sql or "").strip()
        if not cleaned:
            raise ValueError("SQL query must be non-empty.")

        bound_params = tuple(params or ())
        with self.store.transaction() as conn:
            if bound_params:
                cur = conn.execute(cleaned, bound_params)
                if cur.description is not None:
                    cols = [col[0] for col in cur.description]
                    fetched = [dict(r) for r in cur.fetchall()]
                    return {
                        "columns": cols,
                        "rows": fetched,
                        "rowcount": len(fetched),
                    }
                return {
                    "columns": [],
                    "rows": [],
                    "rowcount": cur.rowcount if cur.rowcount >= 0 else 0,
                }

            # Support multi-statement SQL blocks (even on a single line) when no positional params are bound
            statements: List[str] = []
            buf: List[str] = []
            for ch in cleaned:
                buf.append(ch)
                if ch == ";":
                    candidate = "".join(buf)
                    if sqlite3.complete_statement(candidate):
                        stmt_clean = candidate.strip()
                        if stmt_clean and stmt_clean != ";":
                            statements.append(stmt_clean)
                        buf.clear()
            if buf:
                rem = "".join(buf).strip()
                if rem and not all(
                    not ln.strip() or ln.strip().startswith("--")
                    for ln in rem.splitlines()
                ):
                    statements.append(rem)
            if not statements:
                statements = [cleaned]

            last_cols: List[str] = []
            last_rows: List[Dict[str, Any]] = []
            total_rowcount = 0
            for stmt in statements:
                cur = conn.execute(stmt)
                if cur.description is not None:
                    last_cols = [col[0] for col in cur.description]
                    last_rows = [dict(r) for r in cur.fetchall()]
                    total_rowcount = len(last_rows)
                elif cur.rowcount and cur.rowcount > 0:
                    total_rowcount += cur.rowcount

            return {
                "columns": last_cols,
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
    """Validate that a SQLite plan has intact ordering, unique IDs, and valid dependencies."""
    errors: List[str] = []
    warnings: List[str] = []

    plan = plan_store.get_plan(plan_id)
    if plan is None:
        return {"valid": False, "errors": [f"Plan '{plan_id}' missing in SQLite."], "warnings": []}

    stored_tasks = plan_store.list_tasks(plan_id)
    stored_ids = [t["id"] for t in stored_tasks]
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
        actual_subsequence = [tid for tid in stored_ids if tid in expected_set]
        if actual_subsequence != expected_list:
            errors.append(
                f"Task relative ordering mismatch: expected {expected_list}, got {actual_subsequence}"
            )

    for task in stored_tasks:
        tid = task["id"]
        for dep in task.get("depends_on") or []:
            if dep == tid:
                warnings.append(f"Task '{tid}' has self-dependency.")
            elif dep not in stored_id_set:
                warnings.append(f"Task '{tid}' references missing dependency '{dep}'.")

    return {
        "valid": len(errors) == 0,
        "task_count": len(stored_tasks),
        "errors": errors,
        "warnings": warnings,
    }
