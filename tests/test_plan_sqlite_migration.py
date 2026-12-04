"""Tests for the unified SQLite plan/task schema, JSON migration, validation, and compatibility."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from graph import create_orchestrator_graph
from plan_manager import (
    get_task_from_progress,
    run_jq_update_progress,
    update_task_scratch_notes,
)
from plan_store import (
    PlanStore,
    migrate_json_plan_to_sqlite,
    validate_migrated_plan,
)
from workspace import WorkspaceManager


def test_unified_plan_tables_and_cascades(tmp_path: Path):
    ps = PlanStore(db_path=tmp_path / "plans.db")
    tables = set(ps.store.list_tables())
    assert {
        "plans",
        "tasks",
        "task_dependencies",
        "task_notes",
        "plan_migration_provenance",
    }.issubset(tables)

    ps.upsert_plan("demo", project="demo", description="Demo roadmap")
    ps.upsert_task(
        "demo",
        {
            "id": "t1",
            "title": "First task",
            "phase": "p1",
            "status": "pending",
            "requirements": ["Req 1"],
            "context": ["src/**"],
            "depends_on": [],
            "notes": "Initial setup note",
            "priority": "high",
        },
        position=0,
    )
    ps.upsert_task(
        "demo",
        {
            "id": "t2",
            "title": "Second task",
            "phase": "p1",
            "status": "pending",
            "requirements": ["Req 2"],
            "context": ["tests/**"],
            "depends_on": ["t1"],
            "notes": "",
        },
        position=1,
    )

    ps.update_task_status_and_notes("demo", "t1", status="done", notes="Completed t1")
    history = ps.get_task_notes_history("demo", "t1")
    assert len(history) == 2
    assert history[0]["content"] == "Initial setup note"
    assert history[1]["content"] == "Completed t1"
    assert history[1]["status_at_note"] == "done"

    t1 = ps.get_task("demo", "t1")
    assert t1 is not None
    assert t1["priority"] == "high"  # Contextual metadata preserved


def test_fragmented_json_migration_preserves_order_metadata_and_provenance(tmp_path: Path):
    plan_dir = tmp_path / "plan"
    tasks_dir = plan_dir / "tasks"
    done_dir = tasks_dir / "done"
    done_dir.mkdir(parents=True)

    # Historical done task in tasks/done/
    (done_dir / "bootstrap-env.json").write_text(
        json.dumps(
            {
                "id": "bootstrap-env",
                "title": "Bootstrap Env",
                "phase": "phase-1",
                "status": "done",
                "requirements": ["Create .env.example"],
                "context": [".env.example"],
                "depends_on": [],
                "notes": "Completed in phase 1",
            }
        ),
        encoding="utf-8",
    )

    # Supplemental task file with extra requirements + historical done task in tasks/
    (tasks_dir / "core-tools.json").write_text(
        json.dumps(
            {
                "id": "core-tools",
                "title": "Core Tools",
                "phase": "phase-2",
                "status": "done",
                "requirements": ["Implement file and git tools"],
                "context": ["tools/**"],
                "depends_on": ["bootstrap-env"],
                "notes": "All tools tested",
            }
        ),
        encoding="utf-8",
    )
    (tasks_dir / "alpha-feature.json").write_text(
        json.dumps(
            {
                "id": "alpha-feature",
                "title": "Alpha Feature",
                "phase": "phase-3",
                "status": "pending",
                "requirements": ["Backfilled requirement from tasks/alpha-feature.json"],
                "context": ["alpha.py"],
                "depends_on": ["core-tools"],
                "owner": "team-core",
            }
        ),
        encoding="utf-8",
    )

    progress_file = plan_dir / "progress.json"
    progress_order = ["alpha-feature", "beta-feature", "gamma-feature"]
    progress_file.write_text(
        json.dumps(
            {
                "project": "frag-app",
                "description": "Fragmented JSON migration test",
                "status_values": ["pending", "in_progress", "blocked", "review", "done"],
                "tasks": [
                    {
                        "id": "alpha-feature",
                        "title": "Alpha Feature",
                        "phase": "phase-3",
                        "status": "in_progress",  # progress.json status wins over tasks/*.json
                        "requirements": [],  # empty -> backfilled from tasks/alpha-feature.json
                        "context": ["alpha.py"],
                        "depends_on": ["core-tools"],
                        "notes": "Active work",
                    },
                    {
                        "id": "beta-feature",
                        "title": "Beta Feature",
                        "phase": "phase-3",
                        "status": "pending",
                        "requirements": ["Build beta"],
                        "context": ["beta.py"],
                        "depends_on": ["alpha-feature"],
                        "notes": "",
                    },
                    {
                        "id": "gamma-feature",
                        "title": "Gamma Feature",
                        "phase": "phase-4",
                        "status": "pending",
                        "requirements": ["Build gamma"],
                        "context": ["gamma.py"],
                        "depends_on": ["beta-feature", "core-tools"],
                        "notes": "",
                    },
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    report = migrate_json_plan_to_sqlite(progress_file)
    assert report["validation"]["valid"] is True
    assert report["validation"]["warnings"] == []
    assert report["tasks_migrated"] == 5

    ps = PlanStore(db_path=plan_dir / "orchestrator.db")
    stored = ps.list_tasks("frag-app")
    stored_ids = [t["id"] for t in stored]
    assert stored_ids == [
        "bootstrap-env",
        "core-tools",
        "alpha-feature",
        "beta-feature",
        "gamma-feature",
    ]

    alpha = ps.get_task("frag-app", "alpha-feature")
    assert alpha is not None
    assert alpha["status"] == "in_progress"
    assert alpha["requirements"] == ["Backfilled requirement from tasks/alpha-feature.json"]
    assert alpha["owner"] == "team-core"

    gamma = ps.get_task("frag-app", "gamma-feature")
    assert gamma is not None
    assert gamma["depends_on"] == ["beta-feature", "core-tools"]  # exact dep_order preserved

    prov = ps.get_migration_provenance("frag-app")
    kinds = {p["source_kind"] for p in prov}
    assert {"progress_json", "task_json", "done_task_json"}.issubset(kinds)

    # Roundtrip export and re-validate
    exported_path = tmp_path / "exported_progress.json"
    ps.export_to_progress_json("frag-app", exported_path)
    exported_data = json.loads(exported_path.read_text(encoding="utf-8"))
    assert [t["id"] for t in exported_data["tasks"]] == stored_ids


def test_real_repository_plan_snapshot_migration(tmp_path: Path):
    """Migrate a snapshot copy of this repository's plan/ directory and confirm zero data loss."""
    repo_root = Path(__file__).resolve().parent.parent
    real_plan = repo_root / "plan"
    snap_plan = tmp_path / "plan"
    snap_plan.mkdir()
    shutil.copy2(real_plan / "progress.json", snap_plan / "progress.json")
    if (real_plan / "tasks").is_dir():
        shutil.copytree(real_plan / "tasks", snap_plan / "tasks")

    orig_progress = json.loads((snap_plan / "progress.json").read_text(encoding="utf-8"))
    expected_progress_order = [t["id"] for t in orig_progress["tasks"]]

    report = migrate_json_plan_to_sqlite(snap_plan / "progress.json")
    assert report["validation"]["valid"] is True
    assert report["validation"]["errors"] == []
    assert report["validation"]["warnings"] == []

    ps = PlanStore(db_path=snap_plan / "orchestrator.db")
    validation = validate_migrated_plan(
        ps,
        report["plan_id"],
        expected_progress_order=expected_progress_order,
    )
    assert validation["valid"] is True


def test_pure_sqlite_workflow_without_progress_json_on_disk():
    """Verify OrchestratorEngine executes end-to-end purely from SQLite when progress.json is absent."""
    cache_root = Path.home() / ".cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache_root) as tmpdir:
        repo_dir = Path(tmpdir) / "pure_sqlite_proj"
        repo_dir.mkdir()
        subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "agent@example.com"], cwd=repo_dir, check=True)
        subprocess.run(["git", "config", "user.name", "Test Agent"], cwd=repo_dir, check=True)
        (repo_dir / "README.md").write_text("# SQLite Native Plan\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)

        plan_dir = repo_dir / "plan"
        plan_dir.mkdir()
        db_file = plan_dir / "orchestrator.db"
        virtual_progress_path = plan_dir / "progress.json"  # Intentionally NOT created on disk!

        ps = PlanStore(db_path=db_file)
        plan_id = "pure_sqlite_proj"
        ps.upsert_plan(plan_id, project=plan_id, description="Pure SQLite execution")
        ps.upsert_task(
            plan_id,
            {
                "id": "sqlite-only-task",
                "title": "SQLite Only Task",
                "phase": "phase-1",
                "status": "pending",
                "requirements": ["Write sqlite_ok.txt"],
                "context": ["sqlite_ok.txt"],
                "depends_on": [],
                "notes": "",
            },
            position=0,
        )
        assert not virtual_progress_path.exists()

        def mock_writer(ws, spec, attempts, feedback):
            (ws.worktree_path / "sqlite_ok.txt").write_text("ok", encoding="utf-8")
            return "Tests passed."

        mgr = WorkspaceManager(repo_root=repo_dir)
        app = create_orchestrator_graph(
            repo_root=repo_dir,
            progress_file=virtual_progress_path,
            db_path=db_file,
            workspace_manager=mgr,
            validation_runner=mock_writer,
        )
        final_state = app.invoke({"logs": []})
        assert final_state.get("review_status") == "COMPLETED"
        assert (repo_dir / "sqlite_ok.txt").read_text(encoding="utf-8") == "ok"
        assert not virtual_progress_path.exists()

        completed_task = get_task_from_progress("sqlite-only-task", virtual_progress_path)
        assert completed_task is not None
        assert completed_task["status"] == "done"

        notes_hist = ps.get_task_notes_history(plan_id, "sqlite-only-task")
        assert len(notes_hist) >= 2
