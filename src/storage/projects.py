"""Project registry repository for the ``projects`` table.

Separated from :mod:`storage.task_store` because projects are a distinct
aggregate: they own a path, a Docker image, and a foreign key to a plan.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from storage.migrations import utc_now_iso
from storage.sqlite import SqliteStore
from storage.task_store import PlanStore, derive_plan_id


def slugify_project_id(name: str) -> str:
    """Return a filesystem- and URL-safe slug for a project name."""
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(name).strip()).strip("-").lower()
    if not slug:
        raise ValueError(f"Invalid project name: {name!r}")
    return slug


def infer_default_docker_image(project_dir: Path) -> str:
    """Infer the appropriate worker container image from project markers."""
    project_str = str(project_dir).lower()
    if (
        "android" in project_str
        or (project_dir / "build.gradle").exists()
        or (project_dir / "build.gradle.kts").exists()
        or (project_dir / "app" / "build.gradle").exists()
        or (project_dir / "app" / "build.gradle.kts").exists()
    ):
        return "agentic-android:latest"
    if (
        ((project_dir / "firebase.json").exists() or "firebase" in project_str)
        and (project_dir / "pyproject.toml").exists()
    ):
        return "flex-worker:latest"
    if "firebase" in project_str or (project_dir / "firebase.json").exists():
        return "agentic-firebase:latest"
    return "agentic-pdm:latest"


class ProjectRepository:
    """Manages registered projects in the SQLite ``projects`` table."""

    def __init__(self, store: SqliteStore) -> None:
        self._store = store
        self._store.sync_builtin_migrations()
        self._plans = PlanStore(store)

    @property
    def store(self) -> SqliteStore:
        return self._store

    @property
    def plans(self) -> PlanStore:
        return self._plans

    def register_project(
        self,
        name: str,
        path: str | Path,
        *,
        description: str = "",
        default_image: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Register or update a project and its backing plan."""
        project_path = Path(path).resolve()
        project_id = slugify_project_id(name)
        image = default_image or infer_default_docker_image(project_path)
        plan_id = derive_plan_id(project_id)
        effective_description = description.strip()

        now = utc_now_iso()
        # Insert order is significant: ``plans.project`` references
        # ``projects(id)`` while ``projects.plan_id`` references ``plans(id)``
        # (docs/decisions/0007-plans-project-foreign-key.md), so the project
        # row is written first with a NULL plan_id, then the plan, then the
        # link.
        with self._store.transaction() as connection:
            connection.execute(
                """
                INSERT INTO projects (
                    id, name, path, description, default_image,
                    plan_id, metadata_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name = excluded.name,
                    path = excluded.path,
                    description = CASE WHEN excluded.description != ''
                        THEN excluded.description ELSE projects.description END,
                    default_image = excluded.default_image,
                    metadata_json = excluded.metadata_json,
                    updated_at = excluded.updated_at;
                """,
                (
                    project_id,
                    name.strip(),
                    str(project_path),
                    effective_description,
                    image,
                    json.dumps(metadata or {}),
                    now,
                    now,
                ),
            )

        self._plans.upsert_plan(
            plan_id,
            project=project_id,
            description=effective_description,
            source_path=str(project_path / "plan"),
        )

        with self._store.transaction() as connection:
            connection.execute(
                "UPDATE projects SET plan_id = ?, updated_at = ? WHERE id = ?;",
                (plan_id, now, project_id),
            )
        record = self.get_project(project_id)
        if record is None:  # pragma: no cover - defensive invariant
            raise RuntimeError(f"Failed to read project '{project_id}'.")
        return record

    def list_projects(self) -> List[Dict[str, Any]]:
        """Return all registered projects with task count summaries."""
        with self._store.connection() as connection:
            rows = connection.execute(
                """
                SELECT
                    p.*,
                    COALESCE(SUM(CASE WHEN t.status = 'pending' THEN 1 ELSE 0 END), 0) AS pending_count,
                    COALESCE(SUM(CASE WHEN t.status = 'done' THEN 1 ELSE 0 END), 0) AS done_count,
                    COALESCE(COUNT(t.task_pk), 0) AS total_tasks
                FROM projects p
                LEFT JOIN tasks t ON t.plan_id = p.plan_id
                GROUP BY p.id
                ORDER BY p.name COLLATE NOCASE ASC;
                """
            ).fetchall()
            return [_project_row(row) for row in rows]

    def find_projects(self, id_or_name: str) -> List[Dict[str, Any]]:
        """Return every project whose id or name matches ``id_or_name``.

        Matching is exact on id and case-insensitive on name. Callers that
        require a unique match (for example repo ingestion root resolution)
        should inspect the returned list length to detect ambiguity.
        """
        key = str(id_or_name).strip()
        if not key:
            return []
        with self._store.connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM projects
                WHERE id = ? OR lower(name) = lower(?)
                ORDER BY id ASC;
                """,
                (key, key),
            ).fetchall()
            return [_project_row(row) for row in rows]

    def get_project(self, id_or_name: str) -> Optional[Dict[str, Any]]:
        """Fetch a project by id or case-insensitive name, tolerating slug variants."""
        key = str(id_or_name).strip()
        if not key:
            return None
        with self._store.connection() as connection:
            row = connection.execute(
                "SELECT * FROM projects WHERE id = ? OR lower(name) = lower(?) LIMIT 1;",
                (key.lower(), key),
            ).fetchone()
            if row is None:
                try:
                    slug = slugify_project_id(key)
                except ValueError:
                    slug = ""
                if slug:
                    row = connection.execute(
                        "SELECT * FROM projects WHERE id IN (?, ?, ?) LIMIT 1;",
                        (slug, slug.replace("-", "_"), slug.replace("_", "-")),
                    ).fetchone()
            return _project_row(row) if row is not None else None

    def resolve_plan_id(self, id_or_name: str) -> str:
        """Return the plan id for a project, defaulting to a derived slug."""
        project = self.get_project(id_or_name)
        if project is not None and project.get("plan_id"):
            return str(project["plan_id"])
        return derive_plan_id(id_or_name)

    def get_pending_tasks(self, project_id_or_name: str) -> List[Dict[str, Any]]:
        """Return pending tasks for a project annotated with readiness."""
        plan_id = self.resolve_plan_id(project_id_or_name)
        return self._plans.get_pending_tasks(plan_id)


def _project_row(row: Any) -> Dict[str, Any]:
    record = dict(row)
    record["metadata"] = json.loads(record.get("metadata_json") or "{}")
    return record
