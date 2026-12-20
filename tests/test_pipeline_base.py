"""Tests for shared MCP layer 1 pipeline plumbing."""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from pipelines.base import (  # noqa: E402
    error_result,
    ok_result,
    parse_json_response,
    resolve_model_settings,
    run_pipeline_cli,
)
from logger.telemetry import TelemetryLogger  # noqa: E402


class RecordingTelemetry(TelemetryLogger):
    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.records = []

    def emit(self, record):
        self.records.append(record)
        return True

    def events(self, name):
        return [r for r in self.records if r.get("event") == name]


def test_resolve_model_settings_uses_env_fallbacks(monkeypatch):
    monkeypatch.delenv("TEST_PROVIDER", raising=False)
    monkeypatch.setenv("ROLE_PLANNER_PROVIDER", "deepseek")
    monkeypatch.setenv("ROLE_PLANNER_MODEL", "deepseek-chat")
    provider, model = resolve_model_settings()
    assert provider == "deepseek"
    assert model == "deepseek-chat"


def test_resolve_model_settings_prefers_explicit_args(monkeypatch):
    monkeypatch.setenv("ROLE_PLANNER_PROVIDER", "deepseek")
    monkeypatch.setenv("ROLE_PLANNER_MODEL", "deepseek-chat")
    provider, model = resolve_model_settings("anthropic", "claude-x")
    assert provider == "anthropic"
    assert model == "claude-x"


def test_run_pipeline_cli_runs_runner_and_writes_ok_contract(telemetry):
    captured = {}

    def runner(prompt, project, *, model=None):
        captured["prompt"] = prompt
        captured["project"] = project
        captured["model"] = model
        return ok_result([{"id": "task-001"}])

    stdin = io.StringIO("do the thing\n")
    stdout = io.StringIO()
    rc = run_pipeline_cli(
        runner,
        description="test pipeline",
        argv=["--project", "proj-1"],
        stdin=stdin,
        stdout=stdout,
        model="fake-model",
        telemetry=telemetry,
    )
    assert rc == 0
    assert captured == {
        "prompt": "do the thing",
        "project": "proj-1",
        "model": "fake-model",
    }
    assert json.loads(stdout.getvalue()) == {
        "ok": True,
        "results": [{"id": "task-001"}],
    }


def test_run_pipeline_cli_exits_one_when_runner_reports_error(telemetry):
    def runner(prompt, project, *, model=None):
        return error_result("boom")

    stdout = io.StringIO()
    rc = run_pipeline_cli(
        runner,
        description="test pipeline",
        argv=["--project", "proj-1"],
        stdin=io.StringIO("prompt\n"),
        stdout=stdout,
        telemetry=telemetry,
    )
    assert rc == 1
    assert json.loads(stdout.getvalue()) == {
        "ok": False,
        "error": "boom",
        "results": [],
    }


def test_run_pipeline_cli_catches_runner_exceptions(telemetry):
    def runner(prompt, project, *, model=None):
        raise RuntimeError("kaboom")

    stdout = io.StringIO()
    rc = run_pipeline_cli(
        runner,
        description="test pipeline",
        argv=["--project", "proj-1"],
        stdin=io.StringIO("prompt\n"),
        stdout=stdout,
        telemetry=telemetry,
    )
    assert rc == 1
    payload = json.loads(stdout.getvalue())
    assert payload == {"ok": False, "error": "kaboom", "results": []}


def test_run_pipeline_cli_requires_project_argument():
    def runner(prompt, project, *, model=None):  # pragma: no cover
        return ok_result([])

    try:
        run_pipeline_cli(
            runner,
            description="test pipeline",
            argv=[],
            stdin=io.StringIO("prompt\n"),
            stdout=io.StringIO(),
        )
    except SystemExit as exc:
        assert exc.code == 2
    else:  # pragma: no cover
        raise AssertionError("expected argparse SystemExit")


def test_run_pipeline_cli_tags_lifecycle_records_with_entrypoint():
    telemetry = RecordingTelemetry(enabled=True)

    def runner(prompt, project, *, model=None, telemetry=None):
        return {"ok": True, "count": 2}

    stdout = io.StringIO()
    rc = run_pipeline_cli(
        runner,
        description="repo_ingestion: scan repository",
        agent="repo_ingestion",
        stream="repo_ingestion",
        argv=["--project", "agentic"],
        stdin=io.StringIO(""),
        stdout=stdout,
        require_prompt=lambda args: False,
        telemetry=telemetry,
    )
    assert rc == 0
    for event in ("pipeline_start", "pipeline_complete"):
        records = telemetry.events(event)
        assert len(records) == 1
        assert records[0]["stream"] == "repo_ingestion"
        assert records[0]["entrypoint"] == "repo_ingestion"
        assert records[0]["agent"] == "repo_ingestion"
        assert records[0]["trace_id"]
        assert records[0]["span_id"]
    assert telemetry.events("pipeline_complete")[0]["result_summary"] == "count=2"


def test_run_pipeline_cli_stream_defaults_to_agent_name():
    telemetry = RecordingTelemetry(enabled=True)

    def runner(prompt, project, *, model=None, telemetry=None):
        return {"ok": True, "count": 1}

    run_pipeline_cli(
        runner,
        description="task_groomer: groom tasks",
        agent="task_groomer",
        argv=["--project", "agentic"],
        stdin=io.StringIO(""),
        stdout=io.StringIO(),
        require_prompt=lambda args: False,
        telemetry=telemetry,
    )
    record = telemetry.events("pipeline_complete")[0]
    assert record["stream"] == "task_groomer"
    assert record["entrypoint"] == "task_groomer"


def test_parse_json_response_rejects_wrong_type():
    try:
        parse_json_response('{"a": 1}', list)
    except ValueError as exc:
        assert "expected" not in str(exc) or "list" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected ValueError")
