import subprocess
import tempfile
from pathlib import Path

from graph import (
    END,
    OrchestratorEngine,
    build_orchestrator_compiler,
    create_orchestrator_graph,
    get_task_by_id,
    should_continue_planner,
    should_continue_reviewer,
    update_task_progress,
)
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


def test_should_continue_routing():
    """Legacy routing shims delegate to the declarative predicate registry.

    The canonical routing rules now live in ``pipelines/orchestrator.yaml`` and
    are evaluated by ``dag_schema`` predicates; these shims are thin adapters
    kept for backward compatibility.  See ``tests/test_dag_schema_routing.py``
    for the isolated predicate/routing-API tests.
    """
    assert should_continue_reviewer({"current_task_id": "task-1", "review_status": "APPROVED"}) == "planner"
    assert should_continue_reviewer({"current_task_id": "task-1", "review_status": "REJECTED"}) == "code_writer"
    assert should_continue_reviewer({"current_task_id": "task-1", "review_status": "BLOCKED"}) == END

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

        plan_dir = repo_dir / "plan"
        plan_dir.mkdir(parents=True)
        ps = PlanStore(db_path=plan_dir / "orchestrator.db")
        plan_id = "repo"
        ps.upsert_plan(plan_id, project=plan_id)
        ps.upsert_task(
            plan_id,
            {
                "id": "t1",
                "title": "Task 1",
                "status": "pending",
                "depends_on": [],
                "requirements": ["Create file t1.txt"],
                "context": ["t1.txt"],
                "notes": "",
            },
        )

        def mock_writer(ws, spec, attempts, feedback):
            (ws.worktree_path / "t1.txt").write_text("done!", encoding="utf-8")
            return "Validation tests passed."

        mgr = WorkspaceManager(repo_root=repo_dir)
        app = create_orchestrator_graph(
            repo_root=repo_dir,
            plan_id=plan_id,
            store=ps.store,
            workspace_manager=mgr,
            validation_runner=mock_writer,
        )

        app.invoke({"logs": []})

        assert (repo_dir / "t1.txt").exists()
        assert (repo_dir / "t1.txt").read_text(encoding="utf-8") == "done!"
        assert ps.get_task(plan_id, "t1")["status"] == "done"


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
        ps = PlanStore(db_path=plan_dir / "orchestrator.db")
        plan_id = "repo"
        ps.upsert_plan(plan_id, project=plan_id)
        ps.upsert_task(
            plan_id,
            {
                "id": "failing-task",
                "title": "Failing Task",
                "status": "pending",
                "depends_on": [],
                "requirements": ["Pass impossible test"],
                "context": [],
                "notes": "",
            },
        )

        attempt_log = []

        def failing_writer(ws, spec, attempts, feedback):
            attempt_log.append(attempts)
            return f"Error: Tests FAILED on attempt {attempts}"

        mgr = WorkspaceManager(repo_root=repo_dir)
        app = create_orchestrator_graph(
            repo_root=repo_dir,
            plan_id=plan_id,
            store=ps.store,
            workspace_manager=mgr,
            validation_runner=failing_writer,
        )

        final_state = app.invoke({"logs": []})

        assert attempt_log == [1, 2, 3]
        assert final_state.get("review_status") == "BLOCKED"
        assert ps.get_task(plan_id, "failing-task")["status"] == "blocked"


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
        ps = PlanStore(db_path=plan_dir / "orchestrator.db")
        plan_id = "repo"
        task_spec = {
            "id": "empty-task",
            "title": "Empty Task",
            "requirements": ["Do something"],
            "context": [],
            "status": "pending",
            "depends_on": [],
        }
        ps.upsert_plan(plan_id, project=plan_id)
        ps.upsert_task(plan_id, task_spec)

        mgr = WorkspaceManager(repo_root=repo_dir)
        ws = mgr.provision("empty-task")

        engine = OrchestratorEngine(
            repo_root=repo_dir,
            plan_id=plan_id,
            store=ps.store,
            workspace_manager=mgr,
            validation_runner=None,
        )

        state = {
            "current_task_id": "empty-task",
            "current_task": task_spec,
            "workspace_path": str(ws.worktree_path),
            "workspace_branch": ws.branch_name,
            "base_branch": ws.base_branch,
            "attempt_count": 1,
            "diff": "",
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

        mgr = WorkspaceManager(repo_root=repo_dir)
        ws = mgr.provision("test-anchor")

        engine = OrchestratorEngine(
            repo_root=repo_dir,
            plan_id="my-app",
            workspace_manager=mgr,
        )

        from tools import get_coder_tools

        tools = get_coder_tools()
        tool_map = {t.name: t for t in tools}
        effective_project_dir = ws.worktree_path / "projects" / "my_app"
        effective_project_dir.mkdir(parents=True, exist_ok=True)

        w_res = engine._execute_worker_tool(
            tool_name="write_file",
            tool_args={"path": "hello.txt", "content": "hello world"},
            tool_map=tool_map,
            ws=ws,
            effective_project_dir=effective_project_dir,
        )
        assert "Successfully wrote" in w_res
        assert (effective_project_dir / "hello.txt").exists()
        assert not (project_dir / "hello.txt").exists()

        r_res = engine._execute_worker_tool(
            tool_name="read_file",
            tool_args={"path": "hello.txt"},
            tool_map=tool_map,
            ws=ws,
            effective_project_dir=effective_project_dir,
        )
        assert r_res == "hello world"

        cmd_res = engine._execute_worker_tool(
            tool_name="execute_command",
            tool_args={"command": "pwd"},
            tool_map=tool_map,
            ws=ws,
            effective_project_dir=effective_project_dir,
        )
        assert str(effective_project_dir) in cmd_res

        mgr.teardown(ws, delete_branch=True)


def test_sqlite_plan_single_source_of_truth_and_target_task_selection():
    """Verify SQLite PlanStore serves as sole source of truth and supports target_task_ids cherry-picking."""
    cache_root = Path.home() / ".cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache_root) as tmpdir:
        base = Path(tmpdir)
        repo_dir = base / "repo"
        repo_dir.mkdir()
        _init_git_repo(repo_dir)

        plan_dir = repo_dir / "plan"
        plan_dir.mkdir(parents=True)
        ps = PlanStore(db_path=plan_dir / "orchestrator.db")
        plan_id = "standalone"
        ps.upsert_plan(plan_id, project=plan_id)
        ps.replace_plan_tasks(
            plan_id,
            [
                {
                    "id": "skipped-task",
                    "title": "Skipped Task",
                    "phase": "01-core",
                    "status": "pending",
                    "requirements": ["Should not run when standalone-task is picked"],
                    "context": ["skipped.txt"],
                    "depends_on": [],
                },
                {
                    "id": "standalone-task",
                    "title": "Standalone Task",
                    "phase": "01-core",
                    "status": "pending",
                    "requirements": ["Create output.txt with hello"],
                    "context": ["output.txt"],
                    "depends_on": ["skipped-task"],
                },
            ],
        )

        extracted = get_task_by_id("standalone-task", plan_id, store=ps.store)
        assert extracted is not None
        assert extracted["requirements"] == ["Create output.txt with hello"]

        update_task_progress("standalone-task", plan_id, notes="initial note", store=ps.store)
        updated_entry = get_task_by_id("standalone-task", plan_id, store=ps.store)
        assert updated_entry["notes"] == "initial note"

        received_specs = []

        def mock_writer(ws, spec, attempts, feedback):
            received_specs.append(spec)
            (ws.worktree_path / "output.txt").write_text("hello", encoding="utf-8")
            return "Validation passed."

        mgr = WorkspaceManager(repo_root=repo_dir)
        app = create_orchestrator_graph(
            repo_root=repo_dir,
            plan_id=plan_id,
            store=ps.store,
            workspace_manager=mgr,
            validation_runner=mock_writer,
        )

        # Cherry-pick only standalone-task via target_task_ids
        final_state = app.invoke({"logs": [], "target_task_ids": ["standalone-task"]})
        assert final_state.get("review_status") == "COMPLETED"

        assert len(received_specs) == 1
        assert received_specs[0]["id"] == "standalone-task"
        assert (repo_dir / "output.txt").read_text(encoding="utf-8") == "hello"

        task_final = ps.get_task(plan_id, "standalone-task")
        assert task_final["status"] == "done"
        assert "Approved and merged" in task_final.get("notes", "")
        assert ps.get_task(plan_id, "skipped-task")["status"] == "pending"


# ---------------------------------------------------------------------------
# DAG compiler integration
# ---------------------------------------------------------------------------
def test_create_orchestrator_graph_is_compiled_from_dag():
    """create_orchestrator_graph() must be produced by the DAG compiler."""
    compiler = build_orchestrator_compiler(repo_root=Path(__file__).resolve().parent.parent)
    compiled = compiler.compile()

    # The compiler emits the same wiring as the legacy hand-wired graph.
    assert compiled.entrypoint == "groomer"
    assert set(compiled.edges) == {
        ("groomer", "human_review"),
        ("code_writer", "memory_agent"),
        ("memory_agent", "reviewer"),
    }
    assert set(compiled.conditional_sources()) == {"human_review", "planner", "reviewer"}

    # The compiled LangGraph app exposes the same node set.
    app = create_orchestrator_graph(repo_root=Path(__file__).resolve().parent.parent)
    assert set(app.get_graph().nodes) >= set(compiled.nodes)


def test_create_orchestrator_graph_checkpointer_modes():
    """Checkpointer behaviour is preserved: memory only when interactive."""
    repo_root = Path(__file__).resolve().parent.parent
    non_interactive = create_orchestrator_graph(repo_root=repo_root, interactive=False)
    assert non_interactive.checkpointer is None

    interactive = create_orchestrator_graph(repo_root=repo_root, interactive=True)
    assert interactive.checkpointer is not None


def test_create_orchestrator_graph_accepts_context_payloads():
    """Generic node context payloads can be attached via the factory."""
    from dag_schema import ContextInjection

    repo_root = Path(__file__).resolve().parent.parent
    payload = ContextInjection(text="extra soul", role="soul", label="soul")
    compiler = build_orchestrator_compiler(
        repo_root=repo_root,
        context_payloads={"planner": [payload]},
    )
    assert compiler.node_context(compiler.dag.node("planner"))[-1] is payload
