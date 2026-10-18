"""Unit and integration tests for reviewer structured failure and test diagnostics."""

import json
import subprocess
import tempfile
from pathlib import Path

import pytest
from feedback_parser import parse_test_diagnostics, ParsedFeedback
from graph import create_orchestrator_graph
from workspace import WorkspaceManager


PYTEST_SAMPLE_OUTPUT = """
============================= test session starts ==============================
platform linux -- Python 3.14.0, pytest-8.3.0
rootdir: /workspace
collected 2 items

tests/test_calculator.py .F                                              [100%]

=================================== FAILURES ===================================
__________________________________ test_divide _________________________________

tests/test_calculator.py:28: in test_divide
    assert divide(10, 0) == 0
calculator.py:8: in divide
    return a / b
E   ZeroDivisionError: division by zero

=========================== short test summary info ============================
FAILED tests/test_calculator.py::test_divide - ZeroDivisionError: division by zero
========================= 1 failed, 1 passed in 0.08s ==========================
EXIT CODE: 1
"""

PYTHON_TRACEBACK_SAMPLE = """
Traceback (most recent call last):
  File "src/main.py", line 42, in run_app
    server.start()
  File "src/server.py", line 15, in start
    raise ConnectionRefusedError("Port 8080 already in use")
ConnectionRefusedError: Port 8080 already in use
EXIT CODE: 1
"""


def test_parse_pytest_diagnostics():
    parsed = parse_test_diagnostics(PYTEST_SAMPLE_OUTPUT)
    assert parsed.is_failure is True
    assert len(parsed.failures) == 1

    failure = parsed.failures[0]
    assert failure.test_id == "tests/test_calculator.py::test_divide"
    assert failure.file_path == "tests/test_calculator.py"
    assert failure.line_number == 28
    assert failure.error_type == "ZeroDivisionError"
    assert failure.message == "division by zero"
    assert "return a / b" in (failure.snippet or "")

    formatted = parsed.format_feedback()
    assert "### Reviewer Failure Diagnostics" in formatted
    assert "tests/test_calculator.py::test_divide" in formatted
    assert "tests/test_calculator.py" in formatted
    assert "Line: 28" in formatted
    assert "ZeroDivisionError: division by zero" in formatted


def test_parse_python_traceback():
    parsed = parse_test_diagnostics(PYTHON_TRACEBACK_SAMPLE)
    assert parsed.is_failure is True
    assert len(parsed.failures) == 1

    failure = parsed.failures[0]
    assert failure.file_path == "src/server.py"
    assert failure.line_number == 15
    assert failure.error_type == "ConnectionRefusedError"
    assert "Port 8080 already in use" in (failure.message or "")

    formatted = parsed.format_feedback()
    assert "ConnectionRefusedError" in formatted
    assert "src/server.py" in formatted


def test_parse_passing_output():
    passing_output = "================ 5 passed in 0.23s ================\nEXIT CODE: 0"
    parsed = parse_test_diagnostics(passing_output)
    assert parsed.is_failure is False
    assert len(parsed.failures) == 0
    assert "passed" in parsed.summary.lower()


def _init_git_repo(repo_dir: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "agent@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test Agent"], cwd=repo_dir, check=True)
    readme = repo_dir / "README.md"
    readme.write_text("# Test Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "Initial commit"], cwd=repo_dir, check=True, capture_output=True)


def test_reviewer_feedback_injected_into_worker_retry():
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
                    "id": "retry-task",
                    "title": "Task Requiring Retry",
                    "status": "pending",
                    "depends_on": [],
                    "requirements": ["Fix calculation bug"],
                    "context": ["calc.py"],
                    "notes": "",
                }
            ]
        }
        progress_file.write_text(json.dumps(progress_data, indent=2), encoding="utf-8")

        received_feedback_list = []

        def retry_writer(ws, spec, attempts, feedback):
            received_feedback_list.append(feedback)
            if attempts == 1:
                # Return simulated pytest failure
                return PYTEST_SAMPLE_OUTPUT
            else:
                # Fixed on attempt 2
                (ws.worktree_path / "calc.py").write_text("def divide(a, b): return a / b if b else 0\n", encoding="utf-8")
                return "================ 2 passed in 0.05s ================"

        mgr = WorkspaceManager(repo_root=repo_dir)
        app = create_orchestrator_graph(
            repo_root=repo_dir,
            progress_file=progress_file,
            workspace_manager=mgr,
            validation_runner=retry_writer,
        )

        final_state = app.invoke({"logs": []})

        # Worker was invoked twice
        assert len(received_feedback_list) == 2
        # On attempt 1, feedback was empty
        assert received_feedback_list[0] == ""
        # On attempt 2, worker received structured diagnostics from attempt 1
        assert "tests/test_calculator.py::test_divide" in received_feedback_list[1]
        assert "ZeroDivisionError: division by zero" in received_feedback_list[1]
        assert "Line: 28" in received_feedback_list[1]

        # Reviewer approved on attempt 2
        assert final_state.get("review_status") == "COMPLETED"
        assert (repo_dir / "calc.py").exists()

        # Check master progress.json marked done
        with open(progress_file, "r", encoding="utf-8") as f:
            updated_progress = json.load(f)
        assert updated_progress["tasks"][0]["status"] == "done"

