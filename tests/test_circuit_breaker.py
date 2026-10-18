"""Tests for circuit breaker branch preservation and issue report diagnostics."""

import json
import subprocess
import tempfile
from pathlib import Path

import pytest
from graph import create_orchestrator_graph
from workspace import WorkspaceManager


def _init_git_repo(repo_dir: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "agent@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test Agent"], cwd=repo_dir, check=True)
    readme = repo_dir / "README.md"
    readme.write_text("# Test Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "Initial commit"], cwd=repo_dir, check=True, capture_output=True)


def test_workspace_manager_preserve_branch():
    cache_root = Path.home() / ".cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache_root) as tmpdir:
        base = Path(tmpdir)
        repo_dir = base / "repo"
        repo_dir.mkdir()
        _init_git_repo(repo_dir)

        mgr = WorkspaceManager(repo_root=repo_dir)
        ws = mgr.provision("cb-direct-task")

        # Make changes in worktree
        wip_file = ws.worktree_path / "wip.txt"
        wip_file.write_text("uncommitted work", encoding="utf-8")

        # Preserve onto persistent branch
        target_branch = "circuit-breaker/cb-direct-task"
        res_branch = mgr.preserve_branch(ws, target_branch)
        assert res_branch == target_branch

        # Teardown ephemeral worktree
        mgr.teardown(ws, delete_branch=True)
        assert not ws.worktree_path.exists()

        # Ephemeral branch is gone
        ephemeral_check = subprocess.run(
            ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{ws.branch_name}"],
            cwd=repo_dir,
        )
        assert ephemeral_check.returncode != 0

        # Persistent branch exists and contains the preserved file
        show_file = subprocess.run(
            ["git", "show", f"{target_branch}:wip.txt"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
        )
        assert show_file.returncode == 0
        assert show_file.stdout.strip() == "uncommitted work"


def test_circuit_breaker_preserves_branch_and_issues_md():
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

        task_id = "complex-faulty-task"
        progress_data = {
            "tasks": [
                {
                    "id": task_id,
                    "title": "Complex Faulty Task",
                    "status": "pending",
                    "depends_on": [],
                    "requirements": ["Must pass strict assertion A", "Must handle edge case B"],
                    "context": ["faulty.py"],
                    "notes": "",
                }
            ]
        }
        progress_file.write_text(json.dumps(progress_data, indent=2), encoding="utf-8")

        def broken_writer(ws, spec, attempts, feedback):
            # Write some code that fails
            (ws.worktree_path / "faulty.py").write_text(f"# attempt {attempts} code\n", encoding="utf-8")
            return f"FAILED tests/test_faulty.py::test_case - AssertionError: failed on attempt {attempts}"

        mgr = WorkspaceManager(repo_root=repo_dir)
        app = create_orchestrator_graph(
            repo_root=repo_dir,
            progress_file=progress_file,
            workspace_manager=mgr,
            validation_runner=broken_writer,
        )

        final_state = app.invoke({"logs": []})

        assert final_state.get("review_status") == "BLOCKED"

        # 1. Ephemeral worktree is cleanly removed
        ws_path = Path(final_state.get("workspace_path", repo_dir / ".cache" / task_id))
        assert not ws_path.exists()

        # 2. Persistent branch circuit-breaker/<task_id> exists
        branch_name = f"circuit-breaker/{task_id}"
        show_code = subprocess.run(
            ["git", "show", f"{branch_name}:faulty.py"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
        )
        assert show_code.returncode == 0
        assert "attempt 3 code" in show_code.stdout

        # 3. Issue markdown report was created
        issue_md = plan_dir / f"issues.{task_id}.md"
        assert issue_md.exists()
        issue_text = issue_md.read_text(encoding="utf-8")
        assert f"Circuit Breaker Issue Report: {task_id}" in issue_text
        assert "Must pass strict assertion A" in issue_text
        assert f"Preserved Branch**: `{branch_name}`" in issue_text
        assert "AssertionError: failed on attempt 3" in issue_text
        assert "faulty.py" in issue_text

        # 4. Master progress.json marked blocked with notes
        with open(progress_file, "r", encoding="utf-8") as f:
            updated_progress = json.load(f)
        assert updated_progress["tasks"][0]["status"] == "blocked"
        assert f"issues.{task_id}.md" in updated_progress["tasks"][0]["notes"]
