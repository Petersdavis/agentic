import json
import subprocess
import tempfile
from pathlib import Path

import pytest
from graph import (
    AgentState,
    OrchestratorEngine,
    create_orchestrator_graph,
    should_continue_reviewer,
    should_continue_planner,
    END,
)
from workspace import WorkspaceManager


def _init_git_repo(repo_dir: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "agent@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test Agent"], cwd=repo_dir, check=True)
    readme = repo_dir / "README.md"
    readme.write_text("# Test Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "Initial commit"], cwd=repo_dir, check=True, capture_output=True)


def test_should_continue_routing():
    # Reviewer routing
    assert should_continue_reviewer({"current_task_id": "task-1", "review_status": "APPROVED"}) == "planner"
    assert should_continue_reviewer({"current_task_id": "task-1", "review_status": "REJECTED"}) == "code_writer"
    assert should_continue_reviewer({"current_task_id": "task-1", "review_status": "BLOCKED"}) == END

    # Planner routing
    assert should_continue_planner({"current_task_id": "task-1", "review_status": "PENDING"}) == "code_writer"
    assert should_continue_planner({"current_task_id": "", "review_status": "COMPLETED"}) == END


def test_graph_approval_flow():
    cache_root = Path.home() / ".cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache_root) as tmpdir:
        base = Path(tmpdir)
        repo_dir = base / "repo"
        repo_dir.mkdir()
        _init_git_repo(repo_dir)

        # Setup progress.json
        plan_dir = repo_dir / "plan"
        plan_dir.mkdir(parents=True)
        progress_file = plan_dir / "progress.json"

        progress_data = {
            "tasks": [
                {
                    "id": "t1",
                    "title": "Task 1",
                    "status": "pending",
                    "depends_on": [],
                    "requirements": ["Create file t1.txt"],
                    "context": ["t1.txt"],
                    "notes": "",
                }
            ]
        }
        progress_file.write_text(json.dumps(progress_data, indent=2), encoding="utf-8")

        # Validation runner that simulates successful code writing
        def mock_writer(ws, spec, attempts, feedback):
            (ws.worktree_path / "t1.txt").write_text("done!", encoding="utf-8")
            return "Validation tests passed."

        mgr = WorkspaceManager(repo_root=repo_dir)
        app = create_orchestrator_graph(
            repo_root=repo_dir,
            progress_file=progress_file,
            workspace_manager=mgr,
            validation_runner=mock_writer,
        )

        final_state = app.invoke({"logs": []})

        # Check task completed and merged into main
        assert (repo_dir / "t1.txt").exists()
        assert (repo_dir / "t1.txt").read_text(encoding="utf-8") == "done!"

        # Check progress.json marked done
        with open(progress_file, "r", encoding="utf-8") as f:
            updated_progress = json.load(f)
        assert updated_progress["tasks"][0]["status"] == "done"


def test_graph_circuit_breaker():
    cache_root = Path.home() / ".cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache_root) as tmpdir:
        base = Path(tmpdir)
        repo_dir = base / "repo"
        repo_dir.mkdir()
        _init_git_repo(repo_dir)

        plan_dir = repo_dir / "plan"
        plan_dir.mkdir(parents=True)
        progress_file = plan_dir / "progress.json"

        progress_data = {
            "tasks": [
                {
                    "id": "failing-task",
                    "title": "Failing Task",
                    "status": "pending",
                    "depends_on": [],
                    "requirements": ["Pass impossible test"],
                    "context": [],
                    "notes": "",
                }
            ]
        }
        progress_file.write_text(json.dumps(progress_data, indent=2), encoding="utf-8")

        # Runner that simulates failing validation
        attempt_log = []
        def failing_writer(ws, spec, attempts, feedback):
            attempt_log.append(attempts)
            return f"Error: Tests FAILED on attempt {attempts}"

        mgr = WorkspaceManager(repo_root=repo_dir)
        app = create_orchestrator_graph(
            repo_root=repo_dir,
            progress_file=progress_file,
            workspace_manager=mgr,
            validation_runner=failing_writer,
        )

        final_state = app.invoke({"logs": []})

        # Verify circuit breaker hit exactly 3 attempts
        assert attempt_log == [1, 2, 3]
        assert final_state.get("review_status") == "BLOCKED"

        # Check progress.json marked blocked
        with open(progress_file, "r", encoding="utf-8") as f:
            updated_progress = json.load(f)
        assert updated_progress["tasks"][0]["status"] == "blocked"


def test_reviewer_zero_diff_rejection():
    """Verify Gate 1 zero-diff guard rejects when worker produces no changes."""
    cache_root = Path.home() / ".cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache_root) as tmpdir:
        base = Path(tmpdir)
        repo_dir = base / "repo"
        repo_dir.mkdir()
        _init_git_repo(repo_dir)

        plan_dir = repo_dir / "plan"
        plan_dir.mkdir(parents=True)
        progress_file = plan_dir / "progress.json"

        task_spec = {"id": "empty-task", "title": "Empty Task", "requirements": ["Do something"], "context": [], "status": "pending", "depends_on": []}
        progress_file.write_text(
            json.dumps({"tasks": [task_spec]}),
            encoding="utf-8",
        )

        mgr = WorkspaceManager(repo_root=repo_dir)
        ws = mgr.provision("empty-task")

        engine = OrchestratorEngine(
            repo_root=repo_dir,
            progress_file=progress_file,
            workspace_manager=mgr,
            validation_runner=None,  # Real mode without mock validation_runner
        )

        state = {
            "current_task_id": "empty-task",
            "current_task": task_spec,
            "workspace_path": str(ws.worktree_path),
            "workspace_branch": ws.branch_name,
            "base_branch": ws.base_branch,
            "attempt_count": 1,
            "diff": "",  # ZERO DIFF
            "validation_output": "I explored the workspace and decided to stop.",
            "logs": [],
        }

        res = engine.reviewer_node(state)
        assert res["review_status"] == "REJECTED"
        assert "No git diff or code modifications were produced" in res["feedback"]
        mgr.teardown(ws, delete_branch=True)


def test_execute_worker_tool_anchoring():
    """Verify tool execution is anchored to worktree path and project dir."""
    cache_root = Path.home() / ".cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache_root) as tmpdir:
        base = Path(tmpdir)
        repo_dir = base / "repo"
        repo_dir.mkdir()
        _init_git_repo(repo_dir)

        project_dir = repo_dir / "projects" / "my_app"
        project_dir.mkdir(parents=True)
        plan_dir = project_dir / "plan"
        plan_dir.mkdir(parents=True)
        progress_file = plan_dir / "progress.json"
        progress_file.write_text(json.dumps({"tasks": []}), encoding="utf-8")

        mgr = WorkspaceManager(repo_root=repo_dir)
        ws = mgr.provision("test-anchor")

        engine = OrchestratorEngine(
            repo_root=repo_dir,
            progress_file=progress_file,
            workspace_manager=mgr,
        )

        from tools import get_coder_tools
        tools = get_coder_tools()
        tool_map = {t.name: t for t in tools}
        effective_project_dir = ws.worktree_path / "projects" / "my_app"
        effective_project_dir.mkdir(parents=True, exist_ok=True)

        # 1. Test write_file creates file inside worktree
        w_res = engine._execute_worker_tool(
            tool_name="write_file",
            tool_args={"path": "hello.txt", "content": "hello world"},
            tool_map=tool_map,
            ws=ws,
            effective_project_dir=effective_project_dir,
        )
        assert "Successfully wrote" in w_res
        assert (effective_project_dir / "hello.txt").exists()
        assert not (project_dir / "hello.txt").exists()  # Main repo untouched

        # 2. Test read_file reads from worktree
        r_res = engine._execute_worker_tool(
            tool_name="read_file",
            tool_args={"path": "hello.txt"},
            tool_map=tool_map,
            ws=ws,
            effective_project_dir=effective_project_dir,
        )
        assert r_res == "hello world"

        # 3. Test execute_command cwd is in worktree project dir
        cmd_res = engine._execute_worker_tool(
            tool_name="execute_command",
            tool_args={"command": "pwd"},
            tool_map=tool_map,
            ws=ws,
            effective_project_dir=effective_project_dir,
        )
        assert str(effective_project_dir) in cmd_res

        mgr.teardown(ws, delete_branch=True)


def test_progress_json_single_source_of_truth_without_tasks_dir():
    """Verify workflow executes completely with progress.json as sole source of truth (no tasks/ directory)."""
    from graph import get_task_from_progress, run_jq_update_progress

    cache_root = Path.home() / ".cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache_root) as tmpdir:
        base = Path(tmpdir)
        repo_dir = base / "repo"
        repo_dir.mkdir()
        _init_git_repo(repo_dir)

        plan_dir = repo_dir / "plan"
        plan_dir.mkdir(parents=True)
        progress_file = plan_dir / "progress.json"

        # progress.json is completely self-contained
        progress_data = {
            "project": "standalone",
            "tasks": [
                {
                    "id": "standalone-task",
                    "title": "Standalone Task",
                    "phase": "01-core",
                    "status": "pending",
                    "requirements": ["Create output.txt with hello"],
                    "context": ["output.txt"],
                    "depends_on": [],
                }
            ],
        }
        progress_file.write_text(json.dumps(progress_data, indent=2), encoding="utf-8")

        # 1. Test get_task_from_progress using jq
        extracted = get_task_from_progress("standalone-task", progress_file)
        assert extracted is not None
        assert extracted["id"] == "standalone-task"
        assert extracted["requirements"] == ["Create output.txt with hello"]

        # 2. Test run_jq_update_progress for notes
        run_jq_update_progress("standalone-task", progress_file, notes="initial note")
        updated_entry = get_task_from_progress("standalone-task", progress_file)
        assert updated_entry["notes"] == "initial note"

        # 3. Run complete orchestrator graph WITHOUT passing or creating tasks_dir
        received_specs = []
        def mock_writer(ws, spec, attempts, feedback):
            received_specs.append(spec)
            (ws.worktree_path / "output.txt").write_text("hello", encoding="utf-8")
            return "Validation passed."

        mgr = WorkspaceManager(repo_root=repo_dir)
        app = create_orchestrator_graph(
            repo_root=repo_dir,
            progress_file=progress_file,
            workspace_manager=mgr,
            validation_runner=mock_writer,
        )

        final_state = app.invoke({"logs": []})

        # Worker received complete task specification from progress.json
        assert len(received_specs) == 1
        assert received_specs[0]["id"] == "standalone-task"
        assert received_specs[0]["requirements"] == ["Create output.txt with hello"]

        # Changes committed and merged into main
        assert (repo_dir / "output.txt").exists()
        assert (repo_dir / "output.txt").read_text(encoding="utf-8") == "hello"

        # progress.json updated to done with notes
        with open(progress_file, "r", encoding="utf-8") as f:
            final_progress = json.load(f)
        task_final = final_progress["tasks"][0]
        assert task_final["status"] == "done"
        assert "Approved and merged" in task_final.get("notes", "")

        # Verify no plan/tasks directory was required or created
        assert not (plan_dir / "tasks").exists()

