"""Tests for multi-stream file logging and telemetry."""

import json
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from graph import create_orchestrator_graph
import telemetry as telemetry_module
from telemetry import TelemetryLogger, init_telemetry, set_telemetry
from workspace import WorkspaceManager


def test_telemetry_logger_streams(tmp_path: Path):
    logs_dir = tmp_path / "logs"
    logger = TelemetryLogger(logs_dir)

    logger.log_orchestrator("Planner assigned task-1")
    logger.log_worker("Worker modified file a.py")
    logger.log_container(
        cmd="pytest tests/",
        exit_code=0,
        stdout="2 passed",
        stderr="",
        image="agentic-pdm:latest",
    )

    # Check files exist
    assert logger.orchestrator_log.exists()
    assert logger.worker_log.exists()
    assert logger.container_log.exists()

    orch_content = logger.orchestrator_log.read_text(encoding="utf-8")
    assert "[ORCHESTRATOR] Planner assigned task-1" in orch_content

    worker_content = logger.worker_log.read_text(encoding="utf-8")
    assert "[WORKER] Worker modified file a.py" in worker_content

    container_content = logger.container_log.read_text(encoding="utf-8")
    assert "[CONTAINER]" in container_content
    assert "Image: agentic-pdm:latest" in container_content
    assert "Command: pytest tests/" in container_content
    assert "Exit Code: 0" in container_content
    assert "2 passed" in container_content


class _FakeResponse:
    def __init__(self, status: int = 200) -> None:
        self.status = status

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None


def test_telemetry_logger_pushes_to_loki_when_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    logs_dir = tmp_path / "logs"
    calls: list[tuple[str, bytes | None]] = []

    def fake_urlopen(request, timeout=None):
        url = getattr(request, "full_url", request)
        data = getattr(request, "data", None)
        calls.append((str(url), data))
        if str(url).endswith("/ready"):
            return _FakeResponse(200)
        return _FakeResponse(204)

    monkeypatch.setattr(telemetry_module, "urlopen", fake_urlopen)

    logger = TelemetryLogger(logs_dir, loki_url="http://loki:3100")
    logger.log_orchestrator("Planner assigned task-1")

    assert logger.orchestrator_log.exists()
    assert "Planner assigned task-1" in logger.orchestrator_log.read_text(encoding="utf-8")
    assert calls[0][0] == "http://loki:3100/ready"
    assert calls[1][0] == "http://loki:3100/loki/api/v1/push"

    payload = json.loads(calls[1][1].decode("utf-8"))
    assert payload["streams"][0]["stream"]["component"] == "orchestrator"
    assert payload["streams"][0]["stream"]["app"] == "agentic"
    assert "Planner assigned task-1" in payload["streams"][0]["values"][0][1]


def test_telemetry_logger_falls_back_to_file_when_loki_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    logs_dir = tmp_path / "logs"

    def fake_urlopen(request, timeout=None):
        raise telemetry_module.URLError("offline")

    monkeypatch.setattr(telemetry_module, "urlopen", fake_urlopen)

    logger = TelemetryLogger(logs_dir, loki_url="http://loki:3100")
    logger.log_orchestrator("Planner assigned task-1")

    assert logger.orchestrator_log.exists()
    assert "Planner assigned task-1" in logger.orchestrator_log.read_text(encoding="utf-8")


def _init_git_repo(repo_dir: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "agent@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test Agent"], cwd=repo_dir, check=True)
    readme = repo_dir / "README.md"
    readme.write_text("# Test Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "Initial commit"], cwd=repo_dir, check=True, capture_output=True)


def test_orchestrator_telemetry_integration():
    cache_root = Path.home() / ".cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache_root) as tmpdir:
        base = Path(tmpdir)
        repo_dir = base / "repo"
        repo_dir.mkdir()
        _init_git_repo(repo_dir)

        plan_dir = repo_dir / "plan"
        plan_dir.mkdir(parents=True)
        from plan_store import PlanStore

        ps = PlanStore(db_path=plan_dir / "orchestrator.db")
        plan_id = "repo"
        ps.upsert_plan(plan_id, project=plan_id)
        ps.upsert_task(
            plan_id,
            {
                "id": "telemetry-task",
                "title": "Telemetry Validation Task",
                "status": "pending",
                "depends_on": [],
                "requirements": ["Generate test output"],
                "context": [],
                "notes": "",
            },
        )

        logs_dir = plan_dir / "logs"
        init_telemetry(logs_dir)

        def simple_writer(ws, spec, attempts, feedback):
            (ws.worktree_path / "hello.txt").write_text("hello telemetry", encoding="utf-8")
            return "All tests passed successfully."

        mgr = WorkspaceManager(repo_root=repo_dir)
        app = create_orchestrator_graph(
            repo_root=repo_dir,
            plan_id=plan_id,
            store=ps.store,
            workspace_manager=mgr,
            validation_runner=simple_writer,
        )

        final_state = app.invoke({"logs": []})
        assert final_state.get("review_status") == "COMPLETED"

        # Check that plan/logs/orchestrator.log and plan/logs/worker.log were populated
        orch_log = logs_dir / "orchestrator.log"
        worker_log = logs_dir / "worker.log"

        assert orch_log.exists()
        assert worker_log.exists()

        orch_text = orch_log.read_text(encoding="utf-8")
        assert "Assigned task 'telemetry-task'" in orch_text
        assert "APPROVED and merged" in orch_text

        worker_text = worker_log.read_text(encoding="utf-8")
        assert "Starting work on 'telemetry-task'" in worker_text
        assert "Attempt 1 completed" in worker_text

        # Cleanup global telemetry singleton
        set_telemetry(None)
