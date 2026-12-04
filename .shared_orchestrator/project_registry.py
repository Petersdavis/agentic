"""SQLite-backed Project Registry and workspace project discovery for the CLI."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from plan_store import (
    PlanStore,
    STANDARD_STATUS_VALUES,
    derive_plan_id,
    migrate_json_plan_to_sqlite,
    sync_progress_json_to_sqlite_if_changed,
)
from store import OrchestratorStore, bootstrap_store, utc_now_iso


def slugify_project_id(name: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(name).strip()).strip("-").lower()
    if not slug:
        raise ValueError(f"Invalid project name: {name!r}")
    return slug


def infer_default_docker_image(project_dir: Path) -> str:
    """Infer the appropriate task container image from project markers."""
    proj_str = str(project_dir).lower()
    if (
        "android" in proj_str
        or (project_dir / "build.gradle").exists()
        or (project_dir / "build.gradle.kts").exists()
        or (project_dir / "app" / "build.gradle").exists()
        or (project_dir / "app" / "build.gradle.kts").exists()
    ):
        return "agentic-android:latest"
    if (
        ((project_dir / "firebase.json").exists() or "firebase" in proj_str)
        and (project_dir / "pyproject.toml").exists()
    ):
        return "flex-worker:latest"
    if "firebase" in proj_str or (project_dir / "firebase.json").exists():
        return "agentic-firebase:latest"
    return "agentic-pdm:latest"


class ProjectRegistry:
    """Manages registered projects in the SQLite `projects` table and queries their plans."""

    def __init__(
        self,
        store: Optional[OrchestratorStore] = None,
        db_path: Optional[str | Path] = None,
        workspace_root: Optional[str | Path] = None,
    ) -> None:
        self.workspace_root = (
            Path(workspace_root).resolve()
            if workspace_root is not None
            else Path(__file__).resolve().parent.parent
        )
        default_db = self.workspace_root / "plan" / "orchestrator.db"
        self.store = store or bootstrap_store(db_path=db_path or default_db)
        self.store.sync_builtin_migrations()
        self.plan_store = PlanStore(store=self.store)

    def register_project(
        self,
        name: str,
        path: str | Path,
        *,
        description: str = "",
        default_image: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        sync_plan: bool = True,
    ) -> Dict[str, Any]:
        """Register or update a project in the SQLite `projects` table."""
        proj_path = Path(path).resolve()
        proj_id = slugify_project_id(name)
        eff_image = default_image or infer_default_docker_image(proj_path)
        progress_file = proj_path / "plan" / "progress.json"

        plan_id = derive_plan_id(progress_file if progress_file.is_file() else None, proj_id)
        eff_desc = description.strip()

        if sync_plan and progress_file.is_file():
            try:
                raw_json = json.loads(progress_file.read_text(encoding="utf-8"))
                if not eff_desc and raw_json.get("description"):
                    eff_desc = str(raw_json["description"]).strip()
                sync_progress_json_to_sqlite_if_changed(
                    progress_file,
                    store=self.store,
                    include_tasks_dir=(proj_path / "plan" / "tasks").is_dir(),
                )
            except Exception:
                self.plan_store.upsert_plan(
                    plan_id,
                    project=proj_id,
                    description=eff_desc,
                    source_path=str(progress_file),
                )
        else:
            self.plan_store.upsert_plan(
                plan_id,
                project=proj_id,
                description=eff_desc,
                source_path=str(progress_file),
            )

        now = utc_now_iso()
        meta_json = json.dumps(metadata or {})

        with self.store.transaction() as conn:
            conn.execute(
                """
                INSERT INTO projects (
                    id, name, path, description, default_image,
                    plan_id, metadata_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name = excluded.name,
                    path = excluded.path,
                    description = CASE WHEN excluded.description != '' THEN excluded.description ELSE projects.description END,
                    default_image = excluded.default_image,
                    plan_id = excluded.plan_id,
                    metadata_json = excluded.metadata_json,
                    updated_at = excluded.updated_at;
                """,
                (
                    proj_id,
                    name.strip(),
                    str(proj_path),
                    eff_desc,
                    eff_image,
                    plan_id,
                    meta_json,
                    now,
                    now,
                ),
            )

        rec = self.get_project(proj_id)
        assert rec is not None
        return rec

    def create_project(
        self,
        name: str,
        *,
        description: str = "",
        default_image: Optional[str] = None,
        projects_parent_dir: Optional[str | Path] = None,
    ) -> Dict[str, Any]:
        """Scaffold a brand-new project directory, initialize its plan, and register it."""
        slug = slugify_project_id(name)
        parent = (
            Path(projects_parent_dir).resolve()
            if projects_parent_dir is not None
            else (self.workspace_root / "projects")
        )
        proj_dir = parent / slug
        plan_dir = proj_dir / "plan"
        plan_dir.mkdir(parents=True, exist_ok=True)

        readme = proj_dir / "README.md"
        if not readme.exists():
            readme.write_text(
                f"# {name.strip()}\n\n{description.strip()}\n".strip() + "\n",
                encoding="utf-8",
            )

        progress_file = plan_dir / "progress.json"
        if not progress_file.exists():
            initial_payload = {
                "project": slug,
                "description": description.strip(),
                "status_values": list(STANDARD_STATUS_VALUES),
                "tasks": [],
            }
            progress_file.write_text(json.dumps(initial_payload, indent=2) + "\n", encoding="utf-8")

        return self.register_project(
            name=name.strip(),
            path=proj_dir,
            description=description,
            default_image=default_image,
            sync_plan=True,
        )

    def discover_projects(self, include_root: bool = True) -> List[Dict[str, Any]]:
        """Auto-discover workspace root and `projects/*` directories into the SQLite registry."""
        if include_root and (self.workspace_root / "plan" / "progress.json").is_file():
            self.register_project(
                name=self.workspace_root.name,
                path=self.workspace_root,
                sync_plan=True,
            )

        projects_dir = self.workspace_root / "projects"
        if projects_dir.is_dir():
            for child in sorted(projects_dir.iterdir(), key=lambda p: p.name.lower()):
                if not child.is_dir() or child.name.startswith("."):
                    continue
                # Skip if path already registered under another name
                existing_by_path = self.get_project_by_path(child)
                if existing_by_path is not None:
                    if (child / "plan" / "progress.json").is_file():
                        sync_progress_json_to_sqlite_if_changed(
                            child / "plan" / "progress.json",
                            store=self.store,
                            include_tasks_dir=(child / "plan" / "tasks").is_dir(),
                        )
                    continue
                self.register_project(
                    name=child.name,
                    path=child,
                    sync_plan=True,
                )

        return self.list_projects()

    def list_projects(self) -> List[Dict[str, Any]]:
        """Return all registered projects ordered by name with task count summaries."""
        with self.store.connection() as conn:
            rows = conn.execute(
                """
                SELECT
                    p.*,
                    COALESCE(SUM(CASE WHEN t.status = 'pending' THEN 1 ELSE 0 END), 0) AS pending_count,
                    COALESCE(SUM(CASE WHEN t.status = 'done' THEN 1 ELSE 0 END), 0) AS done_count,
                    COALESCE(COUNT(t.id), 0) AS total_tasks
                FROM projects p
                LEFT JOIN tasks t ON t.plan_id = p.plan_id
                GROUP BY p.id
                ORDER BY p.name COLLATE NOCASE ASC;
                """
            ).fetchall()
            out: List[Dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                d["metadata"] = json.loads(d.get("metadata_json") or "{}")
                out.append(d)
            return out

    def get_project(self, id_or_name: str) -> Optional[Dict[str, Any]]:
        key = str(id_or_name).strip()
        if not key:
            return None
        with self.store.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM projects
                WHERE id = ? OR lower(name) = lower(?)
                LIMIT 1;
                """,
                (key.lower(), key),
            ).fetchone()
            if row is None:
                try:
                    slug = slugify_project_id(key)
                    alt_slug = slug.replace("-", "_")
                    alt_hyphen = slug.replace("_", "-")
                    row = conn.execute(
                        "SELECT * FROM projects WHERE id IN (?, ?, ?) LIMIT 1;",
                        (slug, alt_slug, alt_hyphen),
                    ).fetchone()
                except ValueError:
                    row = None
            if row is None:
                return None
            d = dict(row)
            d["metadata"] = json.loads(d.get("metadata_json") or "{}")
            return d

    def get_project_by_path(self, path: str | Path) -> Optional[Dict[str, Any]]:
        resolved = str(Path(path).resolve())
        with self.store.connection() as conn:
            row = conn.execute(
                "SELECT * FROM projects WHERE path = ? LIMIT 1;",
                (resolved,),
            ).fetchone()
            if row is None:
                return None
            d = dict(row)
            d["metadata"] = json.loads(d.get("metadata_json") or "{}")
            return d

    def get_pending_tasks(self, project_id_or_name: str) -> List[Dict[str, Any]]:
        """Query pending tasks from SQLite for a project, annotated with `ready` / `unmet_dependencies`."""
        proj = self.get_project(project_id_or_name)
        if proj is None:
            raise KeyError(f"Unknown project: '{project_id_or_name}'")
        plan_id = proj.get("plan_id") or proj["id"]

        # Ensure latest progress.json edits on disk are reflected before querying
        progress_path = Path(proj["path"]) / "plan" / "progress.json"
        if progress_path.is_file():
            sync_progress_json_to_sqlite_if_changed(progress_path, store=self.store)

        all_tasks = self.plan_store.list_tasks(plan_id)
        done_ids = {t["id"] for t in all_tasks if t.get("status") == "done"}

        pending: List[Dict[str, Any]] = []
        for t in all_tasks:
            if t.get("status") == "pending":
                unmet = [d for d in (t.get("depends_on") or []) if d not in done_ids]
                item = dict(t)
                item["unmet_dependencies"] = unmet
                item["ready"] = len(unmet) == 0
                pending.append(item)
        return pending


def format_pending_tasks_summary(pending_tasks: List[Dict[str, Any]]) -> str:
    """Format concise human-readable summaries of pending tasks from SQLite."""
    if not pending_tasks:
        return "  (No pending tasks in plan)"

    lines: List[str] = []
    for idx, task in enumerate(pending_tasks, start=1):
        tid = task["id"]
        title = task.get("title") or tid
        phase = task.get("phase") or "backlog"
        reqs = task.get("requirements") or []
        unmet = task.get("unmet_dependencies") or []
        readiness = "READY" if not unmet else f"WAITING ON: {', '.join(unmet)}"
        first_req = f" — {reqs[0]}" if reqs else ""
        if len(first_req) > 85:
            first_req = first_req[:82] + "..."
        lines.append(
            f"  {idx}. [{readiness}] {tid} ({phase}): {title} "
            f"[{len(reqs)} req(s)]{first_req}"
        )
    return "\n".join(lines)
