"""Unified SQLite plan/task store, JSON-to-SQLite migration, validation, and compatibility bridge.

Replaces fragmented `plan/progress.json` + `plan/tasks/*.json` workflows with a single
SQLite source of truth (`plans`, `tasks`, `task_dependencies`, `task_notes`,
`plan_migration_provenance`) while keeping legacy JSON readers/writers synchronized.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from store import OrchestratorStore, bootstrap_store, utc_now_iso


STANDARD_STATUS_VALUES = ["pending", "in_progress", "blocked", "review", "done"]
_CORE_TASK_KEYS = frozenset(
    {"id", "title", "phase", "status", "requirements", "context", "depends_on", "notes"}
)


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def derive_plan_id(
    progress_file: Optional[str | Path] = None,
    project_name: Optional[str] = None,
) -> str:
    """Derive a stable plan identifier from project name or progress.json path."""
    if project_name and str(project_name).strip():
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(project_name).strip()).strip("-").lower()
        if slug:
            return slug

    if progress_file is not None:
        p = Path(progress_file).resolve()
        if p.exists():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                proj = str(data.get("project") or "").strip()
                if proj:
                    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", proj).strip("-").lower()
                    if slug:
                        return slug
            except Exception:
                pass
        # Typically <repo>/plan/progress.json -> repo name
        parent_name = p.parent.parent.name if p.parent.name == "plan" else p.parent.name
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", parent_name).strip("-").lower()
        if slug:
            return slug

    return "default"


def _topological_sort_tasks(tasks: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Deterministically order historical tasks so prerequisites precede dependents."""
    if not tasks:
        return []
    by_id = {str(t["id"]): t for t in tasks if t.get("id")}
    in_degree: Dict[str, int] = {tid: 0 for tid in by_id}
    dependents: Dict[str, List[str]] = {tid: [] for tid in by_id}

    for tid, task in by_id.items():
        for dep in task.get("depends_on") or []:
            dep_str = str(dep)
            if dep_str in by_id and dep_str != tid:
                in_degree[tid] += 1
                dependents[dep_str].append(tid)

    ready = sorted([tid for tid, deg in in_degree.items() if deg == 0])
    ordered_ids: List[str] = []
    while ready:
        current = ready.pop(0)
        ordered_ids.append(current)
        for nxt in sorted(dependents[current]):
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                ready.append(nxt)
                ready.sort()

    # Append any cycle participants in deterministic ID order so nothing is dropped
    if len(ordered_ids) < len(by_id):
        remaining = sorted(tid for tid in by_id if tid not in set(ordered_ids))
        ordered_ids.extend(remaining)

    return [by_id[tid] for tid in ordered_ids]


class PlanStore:
    """SQLite-backed plan and task repository built on `OrchestratorStore`."""

    def __init__(
        self,
        store: Optional[OrchestratorStore] = None,
        db_path: Optional[str | Path] = None,
    ) -> None:
        self.store = store or bootstrap_store(db_path=db_path)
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
                eff_pos = int(position)

            self._upsert_task_in_tx(conn, plan_id, task, eff_pos, now, author=author)

        fetched = self.get_task(plan_id, str(task["id"]))
        assert fetched is not None
        return fetched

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

    def record_provenance(
        self,
        plan_id: str,
        *,
        source_file: str,
        source_kind: str,
        source_sha256: str,
        task_id: Optional[str] = None,
        records_migrated: int = 1,
        details: Optional[Dict[str, Any]] = None,
    ) -> int:
        with self.store.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO plan_migration_provenance (
                    plan_id, task_id, source_file, source_kind,
                    source_sha256, records_migrated, details_json, migrated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    plan_id,
                    task_id,
                    source_file,
                    source_kind,
                    source_sha256,
                    int(records_migrated),
                    json.dumps(details or {}),
                    utc_now_iso(),
                ),
            )
            return int(cur.lastrowid or 0)

    def get_migration_provenance(self, plan_id: str) -> List[Dict[str, Any]]:
        with self.store.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM plan_migration_provenance
                WHERE plan_id = ?
                ORDER BY id ASC;
                """,
                (plan_id,),
            ).fetchall()
            out: List[Dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                d["details"] = json.loads(d.get("details_json") or "{}")
                out.append(d)
            return out

    def get_latest_synced_sha256(self, plan_id: str, source_file: str) -> Optional[str]:
        with self.store.connection() as conn:
            row = conn.execute(
                """
                SELECT source_sha256
                FROM plan_migration_provenance
                WHERE plan_id = ?
                  AND source_file = ?
                  AND source_kind IN ('progress_json', 'sync', 'export')
                ORDER BY id DESC
                LIMIT 1;
                """,
                (plan_id, source_file),
            ).fetchone()
            return str(row["source_sha256"]) if row else None

    def export_to_dict(self, plan_id: str) -> Dict[str, Any]:
        """Serialize a plan and its ordered tasks back into canonical progress.json format."""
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

    def export_to_progress_json(self, plan_id: str, progress_file: str | Path) -> Path:
        """Atomically write a SQLite plan to `progress.json` and record export provenance."""
        target = Path(progress_file).resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = self.export_to_dict(plan_id)
        serialized = json.dumps(payload, indent=2) + "\n"
        tmp_path = target.with_suffix(target.suffix + ".tmp")
        tmp_path.write_text(serialized, encoding="utf-8")
        os.replace(tmp_path, target)

        sha = _sha256_bytes(serialized.encode("utf-8"))
        self.record_provenance(
            plan_id,
            source_file=str(target),
            source_kind="export",
            source_sha256=sha,
            records_migrated=len(payload["tasks"]),
        )
        return target


def _merge_task_dicts(authoritative: Dict[str, Any], supplemental: Dict[str, Any]) -> Dict[str, Any]:
    """Merge supplemental `tasks/<id>.json` metadata into authoritative `progress.json` entry."""
    merged = dict(supplemental)
    for k, v in authoritative.items():
        if k in ("requirements", "context") and not v and supplemental.get(k):
            merged[k] = supplemental[k]
        elif k == "notes" and not str(v or "").strip() and str(supplemental.get("notes") or "").strip():
            merged["notes"] = supplemental["notes"]
        else:
            merged[k] = v
    return merged


def migrate_json_plan_to_sqlite(
    progress_file: Optional[str | Path] = None,
    *,
    tasks_dir: Optional[str | Path] = None,
    store: Optional[OrchestratorStore] = None,
    db_path: Optional[str | Path] = None,
    plan_id: Optional[str] = None,
    include_tasks_dir: bool = True,
) -> Dict[str, Any]:
    """Migrate `progress.json` and optional `tasks/*.json` (+ `tasks/done/*.json`) into SQLite.

    Preserves:
      - Exact relative order of all tasks listed in `progress.json`.
      - Historical completed tasks from `tasks/*.json` / `tasks/done/*.json` (topologically
        ordered ahead of `progress.json` tasks so dependencies resolve cleanly).
      - All task IDs, phases, statuses, requirements, context globs, notes, and custom metadata.
      - Full migration provenance (source file, kind, SHA-256, record counts).
    """
    p_path = Path(progress_file).resolve() if progress_file else None
    t_dir = Path(tasks_dir).resolve() if tasks_dir else (p_path.parent / "tasks" if p_path else None)

    plan_store = PlanStore(store=store, db_path=db_path or (p_path.parent / "orchestrator.db" if p_path else None))

    progress_data: Dict[str, Any] = {}
    progress_tasks: List[Dict[str, Any]] = []
    provenance_items: List[Dict[str, Any]] = []

    if p_path and p_path.is_file():
        raw_bytes = p_path.read_bytes()
        progress_data = json.loads(raw_bytes.decode("utf-8"))
        progress_tasks = list(progress_data.get("tasks") or [])
        provenance_items.append(
            {
                "source_file": str(p_path),
                "source_kind": "progress_json",
                "source_sha256": _sha256_bytes(raw_bytes),
                "task_id": None,
                "records_migrated": len(progress_tasks),
            }
        )

    supplemental_by_id: Dict[str, Dict[str, Any]] = {}
    if include_tasks_dir and t_dir and t_dir.is_dir():
        for json_file in sorted(t_dir.glob("*.json")):
            raw_b = json_file.read_bytes()
            obj = json.loads(raw_b.decode("utf-8"))
            tid = str(obj.get("id") or json_file.stem).strip()
            obj["id"] = tid
            supplemental_by_id[tid] = obj
            provenance_items.append(
                {
                    "source_file": str(json_file),
                    "source_kind": "task_json",
                    "source_sha256": _sha256_bytes(raw_b),
                    "task_id": tid,
                    "records_migrated": 1,
                }
            )

        done_dir = t_dir / "done"
        if done_dir.is_dir():
            for json_file in sorted(done_dir.glob("*.json")):
                raw_b = json_file.read_bytes()
                obj = json.loads(raw_b.decode("utf-8"))
                tid = str(obj.get("id") or json_file.stem).strip()
                obj["id"] = tid
                obj.setdefault("status", "done")
                if tid not in supplemental_by_id:
                    supplemental_by_id[tid] = obj
                provenance_items.append(
                    {
                        "source_file": str(json_file),
                        "source_kind": "done_task_json",
                        "source_sha256": _sha256_bytes(raw_b),
                        "task_id": tid,
                        "records_migrated": 1,
                    }
                )

    eff_project = str(progress_data.get("project") or "").strip() or derive_plan_id(p_path, plan_id)
    eff_plan_id = plan_id or derive_plan_id(p_path, eff_project)

    extra_plan_meta = {
        k: v
        for k, v in progress_data.items()
        if k not in {"project", "title", "description", "status_values", "tasks"}
    }

    plan_store.upsert_plan(
        eff_plan_id,
        project=eff_project,
        title=str(progress_data.get("title") or ""),
        description=str(progress_data.get("description") or ""),
        status_values=progress_data.get("status_values") or STANDARD_STATUS_VALUES,
        source_path=str(p_path) if p_path else None,
        metadata=extra_plan_meta,
    )

    progress_ids_ordered: List[str] = []
    merged_progress_tasks: List[Dict[str, Any]] = []
    seen_progress_ids: set[str] = set()
    for pt in progress_tasks:
        tid = str(pt["id"]).strip()
        if tid in seen_progress_ids:
            continue
        seen_progress_ids.add(tid)
        progress_ids_ordered.append(tid)
        if tid in supplemental_by_id:
            merged_progress_tasks.append(_merge_task_dicts(pt, supplemental_by_id[tid]))
        else:
            merged_progress_tasks.append(dict(pt))

    extra_tasks = [t for tid, t in supplemental_by_id.items() if tid not in seen_progress_ids]
    done_extras = _topological_sort_tasks([t for t in extra_tasks if t.get("status") == "done"])
    pending_extras = _topological_sort_tasks([t for t in extra_tasks if t.get("status") != "done"])

    unified_ordered_tasks = done_extras + merged_progress_tasks + pending_extras
    stored_tasks = plan_store.replace_plan_tasks(
        eff_plan_id,
        unified_ordered_tasks,
        project=eff_project,
        author="migration",
    )

    for prov in provenance_items:
        plan_store.record_provenance(
            eff_plan_id,
            source_file=prov["source_file"],
            source_kind=prov["source_kind"],
            source_sha256=prov["source_sha256"],
            task_id=prov["task_id"],
            records_migrated=prov["records_migrated"],
        )

    validation = validate_migrated_plan(
        plan_store,
        eff_plan_id,
        expected_progress_order=progress_ids_ordered,
        expected_all_ids=seen_progress_ids | set(supplemental_by_id.keys()),
    )

    return {
        "plan_id": eff_plan_id,
        "project": eff_project,
        "tasks_migrated": len(stored_tasks),
        "progress_tasks_count": len(merged_progress_tasks),
        "supplemental_tasks_count": len(extra_tasks),
        "provenance_records": len(provenance_items),
        "validation": validation,
    }


def validate_migrated_plan(
    plan_store: PlanStore,
    plan_id: str,
    *,
    expected_progress_order: Optional[Sequence[str]] = None,
    expected_all_ids: Optional[set[str]] = None,
) -> Dict[str, Any]:
    """Validate that a SQLite plan has intact ordering, zero data loss, and valid metadata."""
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
            errors.append(f"Lost task IDs during migration: {missing}")

    if expected_progress_order is not None:
        expected_list = list(expected_progress_order)
        expected_set = set(expected_list)
        actual_subsequence = [tid for tid in stored_ids if tid in expected_set]
        if actual_subsequence != expected_list:
            errors.append(
                f"Task relative ordering changed unexpectedly: expected {expected_list}, got {actual_subsequence}"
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


def sync_progress_json_to_sqlite_if_changed(
    progress_file: str | Path,
    store: Optional[OrchestratorStore] = None,
    include_tasks_dir: bool = False,
) -> Tuple[PlanStore, str]:
    """Ensure SQLite `PlanStore` reflects any external changes made to `progress.json`."""
    p_path = Path(progress_file).resolve()
    db_target = p_path.parent / "orchestrator.db"
    plan_store = PlanStore(store=store, db_path=None if store is not None else db_target)
    plan_id = derive_plan_id(p_path)

    if p_path.is_file():
        current_sha = _sha256_file(p_path)
        last_sha = plan_store.get_latest_synced_sha256(plan_id, str(p_path))
        if last_sha != current_sha or plan_store.get_plan(plan_id) is None:
            migrate_json_plan_to_sqlite(
                p_path,
                store=plan_store.store,
                plan_id=plan_id,
                include_tasks_dir=include_tasks_dir,
            )

    return plan_store, plan_id


def _cli() -> None:
    parser = argparse.ArgumentParser(description="SQLite Plan Migration & Validation Tool")
    sub = parser.add_subparsers(dest="command", required=True)

    mig = sub.add_parser("migrate", help="Migrate progress.json + tasks/*.json into SQLite")
    mig.add_argument("progress_file", help="Path to progress.json")
    mig.add_argument("--db", default=None, help="Optional custom SQLite DB path")
    mig.add_argument("--no-tasks-dir", action="store_true", help="Ignore plan/tasks/*.json")

    exp = sub.add_parser("export", help="Export SQLite plan to progress.json")
    exp.add_argument("plan_id", help="Plan ID in SQLite")
    exp.add_argument("output_file", help="Target progress.json path")
    exp.add_argument("--db", required=True, help="Path to SQLite DB")

    args = parser.parse_args()
    if args.command == "migrate":
        report = migrate_json_plan_to_sqlite(
            args.progress_file,
            db_path=args.db,
            include_tasks_dir=not args.no_tasks_dir,
        )
        print(json.dumps(report, indent=2))
    elif args.command == "export":
        ps = PlanStore(db_path=args.db)
        out = ps.export_to_progress_json(args.plan_id, args.output_file)
        print(f"Exported plan '{args.plan_id}' to {out}")


if __name__ == "__main__":
    _cli()
