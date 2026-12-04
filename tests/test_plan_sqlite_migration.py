"""Tests for the unified SQLite plan/task schema, PlanStore CRUD, SQL execution, and validation."""

from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

from graph import create_orchestrator_graph
from plan_manager import get_task_by_id
from plan_store import PlanStore, validate_plan
from workspace import WorkspaceManager


def test_unified_plan_tables_and_cascades(tmp_path: Path):
    ps = PlanStore(db_path=tmp_path / "plans.db")
    tables = set(ps.store.list_tables())
    assert {
        "plans",
        "tasks",
        "task_dependencies",
        "task_notes",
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
    assert t1["priority"] == "high"


def test_plan_store_partial_update_reorder_delete_and_sql_exec(tmp_path: Path):
    ps = PlanStore(db_path=tmp_path / "plans.db")
    ps.upsert_plan("app", project="app", description="App plan")
    for idx, tid in enumerate(["alpha", "beta", "gamma"]):
        ps.upsert_task(
            "app",
            {
                "id": tid,
                "title": f"Task {tid}",
                "phase": "p1",
                "status": "pending",
                "requirements": [f"Implement {tid}"],
                "context": [f"{tid}.py"],
                "depends_on": ["alpha"] if tid != "alpha" else [],
                "notes": "",
            },
            position=idx,
        )

    # Partial update including repositioning gamma to position 0
    updated_gamma = ps.update_task(
        "app",
        "gamma",
        title="Gamma First",
        status="in_progress",
        depends_on=[],
        position=0,
    )
    assert updated_gamma is not None
    assert updated_gamma["title"] == "Gamma First"
    assert updated_gamma["status"] == "in_progress"
    assert [t["id"] for t in ps.list_tasks("app")] == ["gamma", "alpha", "beta"]

    # Reorder explicitly
    reordered = ps.reorder_tasks("app", ["beta", "alpha", "gamma"])
    assert [t["id"] for t in reordered] == ["beta", "alpha", "gamma"]

    # Delete alpha and verify reverse dependency on beta is cleaned
    assert ps.delete_task("app", "alpha") is True
    assert ps.get_task("app", "alpha") is None
    beta = ps.get_task("app", "beta")
    assert beta is not None
    assert beta["depends_on"] == []

    # Execute direct SQL queries and mutations
    sql_res = ps.execute_sql(
        "UPDATE tasks SET status = 'done' WHERE plan_id = 'app' AND id = 'gamma'; "
        "SELECT id, status FROM tasks WHERE plan_id = 'app' ORDER BY position ASC;"
    )
    assert sql_res["rows"] == [
        {"id": "beta", "status": "pending"},
        {"id": "gamma", "status": "done"},
    ]

    val = validate_plan(ps, "app", expected_order=["beta", "gamma"])
    assert val["valid"] is True
    assert val["warnings"] == []


def test_pure_sqlite_workflow_end_to_end():
    """Verify OrchestratorEngine executes end-to-end purely from SQLite."""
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

        ps = PlanStore(db_path=db_file)
        plan_id = "pure-sqlite-proj"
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

        def mock_writer(ws, spec, attempts, feedback):
            (ws.worktree_path / "sqlite_ok.txt").write_text("ok", encoding="utf-8")
            return "Tests passed."

        mgr = WorkspaceManager(repo_root=repo_dir)
        app = create_orchestrator_graph(
            repo_root=repo_dir,
            plan_id=plan_id,
            store=ps.store,
            workspace_manager=mgr,
            validation_runner=mock_writer,
        )
        final_state = app.invoke({"logs": []})
        assert final_state.get("review_status") == "COMPLETED"
        assert (repo_dir / "sqlite_ok.txt").read_text(encoding="utf-8") == "ok"

        completed_task = get_task_by_id("sqlite-only-task", plan_id, store=ps.store)
        assert completed_task is not None
        assert completed_task["status"] == "done"

        notes_hist = ps.get_task_notes_history(plan_id, "sqlite-only-task")
        assert len(notes_hist) >= 2
