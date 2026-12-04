"""Unit and integration tests for the Human-in-the-Loop Backlog Groomer."""

import os
import subprocess
import tempfile
from pathlib import Path

from graph import OrchestratorEngine, create_orchestrator_graph
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command
from plan_store import PlanStore
from workspace import WorkspaceManager


def _init_git_repo(repo_dir: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "agent@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test Agent"], cwd=repo_dir, check=True)
    readme = repo_dir / "README.md"
    readme.write_text("# Test Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "Initial commit"], cwd=repo_dir, check=True, capture_output=True)


def _seed_plan(repo_dir: Path, tasks: list, plan_id: str = "repo") -> PlanStore:
    plan_dir = repo_dir / "plan"
    plan_dir.mkdir(parents=True, exist_ok=True)
    ps = PlanStore(db_path=plan_dir / "orchestrator.db")
    ps.upsert_plan(plan_id, project=plan_id)
    ps.replace_plan_tasks(plan_id, tasks)
    return ps


def test_groomer_physics_and_sanity_check():
    """Verify Pillar 1: Groomer flags impossible/infeasible tasks (e.g. GPU on CPU docker)."""
    cache_root = Path.home() / ".cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache_root) as tmpdir:
        base = Path(tmpdir)
        repo_dir = base / "repo"
        repo_dir.mkdir()
        _init_git_repo(repo_dir)

        ps = _seed_plan(
            repo_dir,
            [
                {
                    "id": "t-gpu",
                    "title": "Train CUDA model",
                    "status": "pending",
                    "depends_on": [],
                    "requirements": ["Requires nvidia cuda gpu accelerator for training"],
                    "context": ["train.py"],
                },
                {
                    "id": "t-empty",
                    "title": "Empty Task",
                    "status": "pending",
                    "depends_on": [],
                    "requirements": [],
                    "context": [],
                },
            ],
        )

        engine = OrchestratorEngine(repo_root=repo_dir, plan_id="repo", store=ps.store)

        state_update = engine.groomer_node({"logs": []})
        summary = state_update.get("grooming_summary", {})
        sanity_issues = summary.get("sanity_issues", [])

        flagged_tasks = [s["task_id"] for s in sanity_issues]
        assert "t-gpu" in flagged_tasks
        assert "t-empty" in flagged_tasks

        report = state_update.get("grooming_report", "")
        assert "PHYSICS & SANITY CHECK" in report
        assert "nvidia cuda" in report.lower() or "gpu" in report.lower()


def test_groomer_infrastructure_credential_detection():
    """Verify Pillar 2: Groomer identifies missing 3rd-party API credentials."""
    cache_root = Path.home() / ".cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache_root) as tmpdir:
        base = Path(tmpdir)
        repo_dir = base / "repo"
        repo_dir.mkdir()
        _init_git_repo(repo_dir)

        ps = _seed_plan(
            repo_dir,
            [
                {
                    "id": "t-polygon",
                    "title": "Fetch stock data from Polygon.io",
                    "status": "pending",
                    "depends_on": [],
                    "requirements": ["Connect to polygon API and retrieve tick bars"],
                    "context": ["market.py"],
                }
            ],
        )

        os.environ.pop("POLYGON_API_KEY", None)

        engine = OrchestratorEngine(repo_root=repo_dir, plan_id="repo", store=ps.store)

        state_update = engine.groomer_node({"logs": []})
        summary = state_update.get("grooming_summary", {})
        missing_creds = summary.get("missing_credentials", [])

        assert len(missing_creds) == 1
        assert missing_creds[0]["env_var"] == "POLYGON_API_KEY"
        assert missing_creds[0]["service"].lower() == "polygon"

        report = state_update.get("grooming_report", "")
        assert "INFRASTRUCTURE & CREDENTIALS" in report
        assert "POLYGON_API_KEY" in report


def test_groomer_proposes_decomposition_without_premature_write():
    """Verify Pillar 3: Groomer proposes decomposition in proposed_plan WITHOUT mutating SQLite prematurely."""
    cache_root = Path.home() / ".cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache_root) as tmpdir:
        base = Path(tmpdir)
        repo_dir = base / "repo"
        repo_dir.mkdir()
        _init_git_repo(repo_dir)

        ps = _seed_plan(
            repo_dir,
            [
                {
                    "id": "t-monolith",
                    "title": "Monolithic Task",
                    "status": "pending",
                    "depends_on": [],
                    "decompose": True,
                    "requirements": ["Refactor database", "Add migrations", "Expose endpoint", "Update docs"],
                    "context": ["db.py", "api.py"],
                },
                {
                    "id": "t-followup",
                    "title": "Followup Task",
                    "status": "pending",
                    "depends_on": ["t-monolith"],
                },
            ],
        )

        engine = OrchestratorEngine(repo_root=repo_dir, plan_id="repo", store=ps.store)

        # 1. Groomer creates proposal
        state_update = engine.groomer_node({"logs": []})
        proposed_plan = state_update.get("proposed_plan", {})
        assert "t-monolith" in proposed_plan.get("decompositions", {})

        # Ensure SQLite plan was NOT mutated yet (deferred until human approval)
        task_ids = [t["id"] for t in ps.list_tasks("repo")]
        assert "t-monolith" in task_ids
        assert "t-monolith-part1" not in task_ids

        # 2. When approved, planner applies proposed_plan atomically
        mock_ws = WorkspaceManager(repo_root=repo_dir)
        engine.workspace_manager = mock_ws
        planner_state = {
            "proposed_plan": proposed_plan,
            "groomer_approved": True,
            "logs": [],
        }
        engine.planner_node(planner_state)

        updated_tasks = ps.list_tasks("repo")
        updated_ids = [t["id"] for t in updated_tasks]
        assert "t-monolith" not in updated_ids
        sub_monolith_ids = [tid for tid in updated_ids if tid.startswith("t-monolith-")]
        assert len(sub_monolith_ids) == 2
        for sm_id in sub_monolith_ids:
            subtask = ps.get_task("repo", sm_id)
            assert subtask is not None
            assert subtask.get("requirements")
            assert subtask.get("context")


def test_groomer_decision_pinning_and_scope_gaps():
    """Verify Pillars 4 & 5: Decision pinning and missing scope gap detection."""
    cache_root = Path.home() / ".cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache_root) as tmpdir:
        base = Path(tmpdir)
        repo_dir = base / "repo"
        repo_dir.mkdir()
        _init_git_repo(repo_dir)

        ps = _seed_plan(
            repo_dir,
            [
                {
                    "id": "t-cache",
                    "title": "Cache Layer",
                    "status": "pending",
                    "depends_on": [],
                    "requirements": [
                        "Choose a caching mechanism: either in-memory vs or redis",
                        "Define sqlalchemy database model for cached entries",
                    ],
                    "context": ["cache.py"],
                }
            ],
        )

        engine = OrchestratorEngine(repo_root=repo_dir, plan_id="repo", store=ps.store)

        state_update = engine.groomer_node({"logs": []})
        summary = state_update.get("grooming_summary", {})

        assert "t-cache" in summary["decision_forks"]
        assert len(summary["scope_gaps"]) > 0
        assert any("migration" in g.lower() for g in summary["scope_gaps"])


def test_groomer_interactive_hitl_loop():
    """Verify Human-in-the-Loop review interrupt and feedback loop."""
    cache_root = Path.home() / ".cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache_root) as tmpdir:
        base = Path(tmpdir)
        repo_dir = base / "repo"
        repo_dir.mkdir()
        _init_git_repo(repo_dir)

        ps = _seed_plan(
            repo_dir,
            [
                {
                    "id": "t-1",
                    "title": "First Task",
                    "status": "pending",
                    "depends_on": [],
                    "requirements": ["Implement simple logic"],
                    "context": ["task.py"],
                }
            ],
        )

        def mock_writer(ws, spec, attempts, feedback):
            (ws.worktree_path / "task.py").write_text("print('hello')", encoding="utf-8")
            return "Passed"

        mgr = WorkspaceManager(repo_root=repo_dir)
        checkpointer = MemorySaver()
        app = create_orchestrator_graph(
            repo_root=repo_dir,
            plan_id="repo",
            store=ps.store,
            workspace_manager=mgr,
            validation_runner=mock_writer,
            interactive=True,
            checkpointer=checkpointer,
        )

        thread_cfg = {"configurable": {"thread_id": "test-hitl-1"}}

        # Step 1: Initial run stops at interrupt
        events_1 = list(app.stream({"logs": []}, thread_cfg))
        assert any("__interrupt__" in ev for ev in events_1)
        interrupt_item = next(ev["__interrupt__"] for ev in events_1 if "__interrupt__" in ev)
        report_text = interrupt_item[0].value
        assert "BACKLOG GROOMER" in report_text

        # Step 2: Human provides natural language instruction (does not accept yet)
        events_2 = list(app.stream(Command(resume="Use Redis instead of local cache"), thread_cfg))
        assert any("__interrupt__" in ev for ev in events_2)
        interrupt_item_2 = next(ev["__interrupt__"] for ev in events_2 if "__interrupt__" in ev)
        report_text_2 = interrupt_item_2[0].value
        assert "Use Redis instead of local cache" in report_text_2

        # Step 3: Human accepts
        events_3 = list(app.stream(Command(resume="accept"), thread_cfg))
        assert not any("__interrupt__" in ev for ev in events_3)
        assert (repo_dir / "task.py").exists()


def test_groomer_runs_end_to_end_in_non_interactive_mode():
    """Verify default non-interactive execution (e.g. CI / automated batch)."""
    cache_root = Path.home() / ".cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache_root) as tmpdir:
        base = Path(tmpdir)
        repo_dir = base / "repo"
        repo_dir.mkdir()
        _init_git_repo(repo_dir)

        ps = _seed_plan(
            repo_dir,
            [
                {
                    "id": "t-quick",
                    "title": "Quick Task",
                    "status": "pending",
                    "depends_on": [],
                    "requirements": ["Write a quick file"],
                    "context": ["quick.txt"],
                }
            ],
        )

        def mock_writer(ws, spec, attempts, feedback):
            (ws.worktree_path / "quick.txt").write_text("done!", encoding="utf-8")
            return "Passed"

        mgr = WorkspaceManager(repo_root=repo_dir)
        app = create_orchestrator_graph(
            repo_root=repo_dir,
            plan_id="repo",
            store=ps.store,
            workspace_manager=mgr,
            validation_runner=mock_writer,
            interactive=False,
        )

        final_state = app.invoke({"logs": []})

        assert "grooming_summary" in final_state
        assert final_state["review_status"] == "COMPLETED"
        assert (repo_dir / "quick.txt").exists()
