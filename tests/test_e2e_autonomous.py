"""End-to-end autonomous execution test suite for the agentic orchestrator."""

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
    readme.write_text("# Autonomous Test Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "Initial commit"], cwd=repo_dir, check=True, capture_output=True)


def test_e2e_autonomous_execution_lifecycle():
    """Verify full transition from pending -> in_progress -> review -> done across dependent tasks."""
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

        # Define 2 sequential tasks with dependencies
        progress_data = {
            "project": "sample-project",
            "tasks": [
                {
                    "id": "step-1-math",
                    "title": "Implement math module",
                    "status": "pending",
                    "depends_on": [],
                    "requirements": ["Create math_utils.py with add and multiply functions"],
                    "context": ["math_utils.py"],
                    "notes": "",
                },
                {
                    "id": "step-2-geometry",
                    "title": "Implement geometry module using math",
                    "status": "pending",
                    "depends_on": ["step-1-math"],
                    "requirements": ["Create geometry.py using math_utils.py"],
                    "context": ["geometry.py"],
                    "notes": "",
                },
            ],
        }
        progress_file.write_text(json.dumps(progress_data, indent=2), encoding="utf-8")

        observed_transitions = []

        def autonomous_worker(ws, spec, attempts, feedback):
            task_id = spec["id"]
            observed_transitions.append(f"{task_id}:worker_exec")

            if task_id == "step-1-math":
                math_file = ws.worktree_path / "math_utils.py"
                math_file.write_text(
                    "def add(a, b):\n    return a + b\n\ndef multiply(a, b):\n    return a * b\n",
                    encoding="utf-8",
                )
                return "math_utils created and passed validation."

            elif task_id == "step-2-geometry":
                geom_file = ws.worktree_path / "geometry.py"
                geom_file.write_text(
                    "from math_utils import multiply\n\ndef area_square(side):\n    return multiply(side, side)\n",
                    encoding="utf-8",
                )
                return "geometry created and passed validation."

            return "Unknown task"

        mgr = WorkspaceManager(repo_root=repo_dir)
        app = create_orchestrator_graph(
            repo_root=repo_dir,
            progress_file=progress_file,
            workspace_manager=mgr,
            validation_runner=autonomous_worker,
        )

        # Run autonomous multi-agent execution loop with zero human intervention
        final_state = app.invoke({"logs": []})

        # 1. Verify all tasks completed and approved
        with open(progress_file, "r", encoding="utf-8") as f:
            final_progress = json.load(f)

        assert final_progress["tasks"][0]["status"] == "done"
        assert "Approved and merged" in final_progress["tasks"][0]["notes"]
        assert final_progress["tasks"][1]["status"] == "done"
        assert "Approved and merged" in final_progress["tasks"][1]["notes"]

        # 2. Verify clean merge into main repo
        assert (repo_dir / "math_utils.py").exists()
        assert (repo_dir / "geometry.py").exists()

        # 3. Verify serial ordering executed sequentially
        assert observed_transitions == ["step-1-math:worker_exec", "step-2-geometry:worker_exec"]


def test_e2e_autonomous_container_execution():
    """Verify autonomous execution using Docker container runner."""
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
            "project": "container-sample",
            "tasks": [
                {
                    "id": "container-calc",
                    "title": "Compute in Docker container",
                    "status": "pending",
                    "depends_on": [],
                    "requirements": ["Execute script in container and store result"],
                    "context": ["calc.txt"],
                    "notes": "",
                }
            ],
        }
        progress_file.write_text(json.dumps(progress_data, indent=2), encoding="utf-8")

        mgr = WorkspaceManager(repo_root=repo_dir)

        def docker_worker(ws, spec, attempts, feedback):
            out = mgr.run_in_container(
                ws, "python -c \"open('calc.txt', 'w').write(str(42 * 2))\""
            )
            assert "EXIT CODE: 0" in out
            return "Container computation succeeded."

        app = create_orchestrator_graph(
            repo_root=repo_dir,
            progress_file=progress_file,
            workspace_manager=mgr,
            validation_runner=docker_worker,
        )

        final_state = app.invoke({"logs": []})

        with open(progress_file, "r", encoding="utf-8") as f:
            progress = json.load(f)
        assert progress["tasks"][0]["status"] == "done"

        # Confirm calc.txt merged to main
        calc_file = repo_dir / "calc.txt"
        assert calc_file.exists()
        assert calc_file.read_text(encoding="utf-8") == "84"
