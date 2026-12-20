"""Tests for /run and /execute streaming integration in the CLI."""

from __future__ import annotations

import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from cli.orchestrator_runner import OrchestratorRunResult  # noqa: E402
from main import build_cli, build_summary_prompt  # noqa: E402


class FakeAgent:
    def __init__(self):
        self.prompts = []

    def chat(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return "summary text"


def test_execute_pauses_master_and_summarizes_on_clean_exit(telemetry):
    agent = FakeAgent()
    outputs = []
    calls = []

    def fake_runner(project, prompt):
        calls.append((project, prompt))
        return OrchestratorRunResult(output="line1\nline2", returncode=0)

    cli = build_cli(
        agent,
        output=outputs.append,
        run_orchestrator=fake_runner,
        telemetry=telemetry,
    )
    cli.handle_input("/project demo")
    result = cli.handle_input("/run do the thing")

    assert calls == [("demo", "do the thing")]
    assert result.output == "summary text"
    assert "line1" in agent.prompts[0]
    assert "demo" in agent.prompts[0]


def test_interrupted_orchestrator_does_not_prompt_master_summary(telemetry):
    agent = FakeAgent()
    cli = build_cli(
        agent,
        output=lambda _: None,
        telemetry=telemetry,
        run_orchestrator=lambda project, prompt: OrchestratorRunResult(
            output="partial", returncode=-2, interrupted=True
        ),
    )
    cli.handle_input("/project demo")
    result = cli.handle_input("/execute")
    assert result.output == ""
    assert agent.prompts == []


def test_failed_orchestrator_reports_code_without_summary(telemetry):
    agent = FakeAgent()
    cli = build_cli(
        agent,
        output=lambda _: None,
        telemetry=telemetry,
        run_orchestrator=lambda project, prompt: OrchestratorRunResult(
            output="boom", returncode=1
        ),
    )
    cli.handle_input("/project demo")
    result = cli.handle_input("/run")
    assert "exited with code 1" in result.output
    assert agent.prompts == []


def test_run_without_active_project_does_not_launch():
    agent = FakeAgent()
    launched = []
    cli = build_cli(
        agent,
        output=lambda _: None,
        run_orchestrator=lambda project, prompt: launched.append(project),
    )
    result = cli.handle_input("/run")
    assert "no active project" in result.output
    assert launched == []


def test_summary_prompt_contains_stdout():
    prompt = build_summary_prompt("p1", "did work")
    assert "did work" in prompt
    assert "p1" in prompt
    assert "1-paragraph" in prompt
