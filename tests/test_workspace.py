import subprocess
import tempfile
from pathlib import Path

from workspace import EphemeralWorkspace, WorkspaceManager


def _init_temp_git_repo(repo_dir: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "agent@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test Agent"], cwd=repo_dir, check=True)
    readme = repo_dir / "README.md"
    readme.write_text("# Test Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "Initial commit"], cwd=repo_dir, check=True, capture_output=True)


def test_workspace_provision_and_teardown():
    with tempfile.TemporaryDirectory() as tmpdir:
        base = Path(tmpdir)
        repo_dir = base / "repo"
        worktrees_dir = base / "worktrees"
        repo_dir.mkdir()
        _init_temp_git_repo(repo_dir)

        mgr = WorkspaceManager(repo_root=repo_dir, worktrees_dir=worktrees_dir)
        ws = mgr.provision(task_id="sample-task-1")

        assert isinstance(ws, EphemeralWorkspace)
        assert ws.worktree_path.exists()
        assert (ws.worktree_path / "README.md").exists()
        assert ws.branch_name == "task/sample-task-1"
        assert ws.base_branch == "main"

        # Verify container mounting args: the whole repo is mounted at its
        # original absolute path (so linked-worktree gitdir pointers resolve),
        # and the container working directory is the worktree's absolute path.
        cmd_args = mgr.get_container_command_args(ws, "pytest")
        repo_root = str(repo_dir.resolve())
        worktree = str(ws.worktree_path.resolve())
        assert f"{repo_root}:{repo_root}" in cmd_args
        assert "-w" in cmd_args
        assert cmd_args[cmd_args.index("-w") + 1] == worktree
        assert "agentic-pdm:latest" in cmd_args

        # Teardown without merge
        mgr.teardown(ws, delete_branch=True)
        assert not ws.worktree_path.exists()


def test_workspace_merge_and_teardown():
    with tempfile.TemporaryDirectory() as tmpdir:
        base = Path(tmpdir)
        repo_dir = base / "repo"
        worktrees_dir = base / "worktrees"
        repo_dir.mkdir()
        _init_temp_git_repo(repo_dir)

        mgr = WorkspaceManager(repo_root=repo_dir, worktrees_dir=worktrees_dir)
        ws = mgr.provision(task_id="feature-task")

        # Create a new file inside the ephemeral worktree
        feature_file = ws.worktree_path / "feature.py"
        feature_file.write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

        # Merge and teardown upon reviewer approval
        summary = mgr.merge_and_teardown(
            ws, commit_message="feat: implement add function"
        )
        assert "Merged 'task/feature-task' into 'main'" in summary
        assert not ws.worktree_path.exists()

        # Verify change is now merged in the main repo
        merged_file = repo_dir / "feature.py"
        assert merged_file.exists()
        assert "def add(a, b):" in merged_file.read_text(encoding="utf-8")


def test_workspace_run_in_container():
    cache_root = Path.home() / ".cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache_root) as tmpdir:
        base = Path(tmpdir)
        repo_dir = base / "repo"
        repo_dir.mkdir()
        _init_temp_git_repo(repo_dir)

        mgr = WorkspaceManager(repo_root=repo_dir)
        ws = mgr.provision(task_id="container-task")
        try:
            out = mgr.run_in_container(
                ws, "python -c \"open('inside_container.txt', 'w').write('ok')\""
            )
            assert "EXIT CODE: 0" in out
            assert (ws.worktree_path / "inside_container.txt").read_text(encoding="utf-8") == "ok"
        finally:
            mgr.teardown(ws)


def test_workspace_git_works_in_container():
    """Regression test: git must work inside the container for a linked worktree.

    The worktree's ``.git`` file points at ``<repo>/.git/worktrees/<name>``.
    Because the whole repo is bind-mounted at its original absolute path, that
    pointer resolves identically inside and outside the container.
    """
    cache_root = Path.home() / ".cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache_root) as tmpdir:
        base = Path(tmpdir)
        repo_dir = base / "repo"
        repo_dir.mkdir()
        _init_temp_git_repo(repo_dir)

        mgr = WorkspaceManager(repo_root=repo_dir)
        ws = mgr.provision(task_id="git-in-container-task")
        try:
            # Make a change so `git status` has something to report.
            (ws.worktree_path / "change.txt").write_text("hello\n", encoding="utf-8")

            status_out = mgr.run_in_container(ws, "git status --porcelain")
            assert "EXIT CODE: 0" in status_out, status_out
            assert "not a git repository" not in status_out, status_out
            assert "change.txt" in status_out, status_out

            diff_out = mgr.run_in_container(ws, "git diff --stat")
            assert "EXIT CODE: 0" in diff_out, diff_out
            assert "not a git repository" not in diff_out, diff_out
        finally:
            mgr.teardown(ws)


def test_merge_with_concurrent_progress_json_changes_and_worktree_recovery():
    """Regression test: planner commits before provision, and merge succeeds even if both
    the orchestrator (in repo_root) and the worker (in the worktree) modify plan/progress.json.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        base = Path(tmpdir)
        repo_dir = base / "repo"
        repo_dir.mkdir()
        _init_temp_git_repo(repo_dir)

        plan_dir = repo_dir / "plan"
        plan_dir.mkdir()
        progress_file = plan_dir / "progress.json"
        progress_file.write_text('{"tasks": [{"id": "t1", "status": "in_progress"}]}\n', encoding="utf-8")

        mgr = WorkspaceManager(repo_root=repo_dir)
        # Planner commits its changes before provisioning
        assert mgr.commit_repo_changes("chore(plan): start task 't1'")

        ws = mgr.provision(task_id="t1")
        # Worktree has the committed progress.json from planner
        assert (ws.worktree_path / "plan" / "progress.json").exists()

        # Worker modifies code AND plan/progress.json inside the worktree
        (ws.worktree_path / "RolloutGate.java").write_text("public class RolloutGate {}\n", encoding="utf-8")
        (ws.worktree_path / "plan" / "progress.json").write_text(
            '{"tasks": [{"id": "t1", "status": "done", "notes": "worker note"}]}\n',
            encoding="utf-8",
        )
        mgr.commit_worktree_changes(ws, "feat(t1): implement rollout gate")

        # Meanwhile orchestrator updates plan/progress.json in repo_root (status="review")
        progress_file.write_text(
            '{"tasks": [{"id": "t1", "status": "review", "notes": "Attempt 1"}]}\n',
            encoding="utf-8",
        )

        # Also verify ensure_worktree restores worktree if directory was removed before merge
        import shutil
        shutil.rmtree(ws.worktree_path)
        assert not ws.worktree_path.exists()
        mgr.ensure_worktree(ws)
        assert ws.worktree_path.exists()
        assert (ws.worktree_path / "RolloutGate.java").exists()

        # Merge and teardown must succeed without conflict on plan/progress.json
        summary = mgr.merge_and_teardown(ws)
        assert "Merged 'task/t1' into 'main'" in summary
        assert not ws.worktree_path.exists()
        assert (repo_dir / "RolloutGate.java").exists()


def test_workspace_venv_mount_and_git_exclude():
    """Verify top-level .venv is bind-mounted into the worktree and excluded from git."""
    with tempfile.TemporaryDirectory() as tmpdir:
        base = Path(tmpdir)
        repo_dir = base / "repo"
        repo_dir.mkdir()
        _init_temp_git_repo(repo_dir)

        top_venv = repo_dir / ".venv"
        top_venv.mkdir()
        (top_venv / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")

        mgr = WorkspaceManager(repo_root=repo_dir)
        ws = mgr.provision(task_id="venv-task")

        cmd_args = mgr.get_container_command_args(ws, "pytest")
        wt_venv = str((ws.worktree_path / ".venv").resolve())
        assert f"{top_venv.resolve()}:{wt_venv}" in cmd_args
        assert f"VIRTUAL_ENV={wt_venv}" in cmd_args
        assert any(arg.startswith(f"PYTHONPATH={ws.worktree_path.resolve()}:{wt_venv}/") for arg in cmd_args)
        assert any(arg.startswith(f"PATH={wt_venv}/bin:") for arg in cmd_args)

        # Ensure the mountpoint directory inside the worktree does not dirty git status
        assert (ws.worktree_path / ".venv").is_dir()
        assert not mgr.commit_worktree_changes(ws, "should be a no-op")

        mgr.teardown(ws)
        assert not ws.worktree_path.exists()
        assert (top_venv / "pyvenv.cfg").is_file()


