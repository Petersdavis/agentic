"""Tests for the deterministic orchestrator agent LangGraph loop."""

from __future__ import annotations

import json
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from langchain_core.language_models.chat_models import BaseChatModel  # noqa: E402
from langchain_core.messages import AIMessage  # noqa: E402
from langchain_core.outputs import ChatGeneration, ChatResult  # noqa: E402

from orchestrator_agent import (  # noqa: E402
    build_fetch_prompt,
    build_output,
    parse_pending_tasks,
    run_orchestrator,
)


class ScriptedModel(BaseChatModel):
    """Fake model returning scripted messages in order."""

    responses: list

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        if not self.responses:
            raise AssertionError("model invoked more times than expected")
        return ChatResult(generations=[ChatGeneration(message=self.responses.pop(0))])


class BoomModel(BaseChatModel):
    """Fake model that always raises."""

    @property
    def _llm_type(self) -> str:
        return "boom"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        raise RuntimeError("boom")


def _json_list(*tasks) -> AIMessage:
    return AIMessage(content=json.dumps(list(tasks)))


def test_parse_pending_tasks_handles_array_and_object():
    assert parse_pending_tasks("[]") == []
    assert parse_pending_tasks('{"results": [{"id": "a"}]}') == [{"id": "a"}]
    assert parse_pending_tasks('```json\n[{"id": "b"}]\n```') == [{"id": "b"}]


def test_loop_stops_when_no_pending_tasks():
    model = ScriptedModel(responses=[_json_list()])
    result = run_orchestrator("", "proj", model=model, task_manager_model=model)
    assert result["ok"] is True
    assert result["results"]["stop_reason"] == "no_pending_tasks"
    assert result["results"]["iterations"] == 0
    assert result["results"]["pending_count"] == 0


def test_loop_runs_until_pending_drains():
    model = ScriptedModel(
        responses=[
            _json_list({"id": "t1", "status": "pending"}),
            AIMessage(content="did t1"),
            _json_list(),
        ]
    )
    result = run_orchestrator("", "proj", model=model, task_manager_model=model)
    payload = result["results"]
    assert payload["stop_reason"] == "no_pending_tasks"
    assert payload["iterations"] == 1
    assert payload["outputs"] == ["did t1"]


def test_circuit_breaker_when_pending_count_unchanged():
    model = ScriptedModel(
        responses=[
            _json_list({"id": "t1"}, {"id": "t2"}),
            AIMessage(content="progress one"),
            _json_list({"id": "t1"}, {"id": "t2"}),
        ]
    )
    result = run_orchestrator("", "proj", model=model, task_manager_model=model)
    payload = result["results"]
    assert payload["stop_reason"] == "circuit_breaker"
    assert payload["iterations"] == 1
    assert payload["pending_count"] == 2
    assert payload["previous_pending_count"] == 2


def test_max_iterations_bounds_the_loop():
    model = ScriptedModel(
        responses=[
            _json_list({"id": "t1"}, {"id": "t2"}, {"id": "t3"}),
            AIMessage(content="one"),
            _json_list({"id": "t1"}, {"id": "t2"}),
            AIMessage(content="two"),
            _json_list({"id": "t1"}),
        ]
    )
    result = run_orchestrator(
        "", "proj", model=model, task_manager_model=model, max_iterations=2
    )
    assert result["results"]["stop_reason"] == "max_iterations"
    assert result["results"]["iterations"] == 2


def test_fetch_error_is_reported():
    result = run_orchestrator(
        "", "proj", model=BoomModel(), task_manager_model=BoomModel()
    )
    assert result["ok"] is False
    assert "fetch_tasks failed" in result["error"]


def test_output_contract_shape():
    payload = build_output(
        {
            "pending_tasks": [],
            "outputs": ["a", "b"],
            "iteration": 2,
            "max_iterations": 5,
        }
    )
    assert payload["ok"] is True
    assert isinstance(payload["summary"], str)
    assert len(payload["summary"]) <= 350
    assert payload["results"]["iterations"] == 2


def test_fetch_prompt_mentions_project():
    assert "proj-x" in build_fetch_prompt("proj-x")


def test_pending_tasks_provider_avoids_task_manager_model():
    projects = []

    def provider(project):
        projects.append(project)
        return [{"id": "t1"}] if len(projects) == 1 else []

    model = ScriptedModel(responses=[AIMessage(content="did t1")])
    result = run_orchestrator(
        "", "proj",
        model=model,
        pending_tasks_provider=provider,
    )
    assert result["ok"] is True
    assert result["results"]["stop_reason"] == "no_pending_tasks"
    assert projects == ["proj", "proj"]


def test_orchestrator_runs_tool_loop_for_tool_calling_models():
    """The orchestrator must execute tool calls rather than ignore them."""
    from langchain_core.tools import tool

    from orchestrator_agent import OrchestratorAgent

    calls: list[str] = []

    @tool("run_pipeline")
    def run_pipeline(pipeline: str, project: str, prompt: str = "") -> str:
        """Record a pipeline invocation."""
        calls.append(f"{pipeline}:{project}")
        return '{"ok": true, "summary": "reviewed"}'

    tool_request = AIMessage(
        content="",
        tool_calls=[
            {
                "name": "run_pipeline",
                "args": {"pipeline": "review_agent", "project": "proj", "prompt": "{}"},
                "id": "call-1",
            }
        ],
    )
    model = ScriptedModel(responses=[tool_request, AIMessage(content="task merged")])
    agent = OrchestratorAgent(
        model=model,
        pending_tasks_provider=lambda project: [{"id": "t1"}] if not calls else [],
        tools=[run_pipeline],
    )
    result = agent.run("", "proj")

    assert calls == ["review_agent:proj"]
    assert result["results"]["outputs"] == ["task merged"]


def test_orchestrator_role_tools_cover_delegation_and_workspace():
    """The orchestrator role must own delegation, git and container tools."""
    from tools.role_tools import resolve_role_tools

    names = {tool.name for tool in resolve_role_tools("orchestrator")}
    assert {"run_pipeline", "run_agent", "execute_command"} <= names
    assert {"git_create_worktree", "git_remove_worktree", "git_commit"} <= names
    assert "docker_exec" in names


def test_default_pending_tasks_provider_reads_plan_store():
    """fetch_tasks reads SQLite instead of asking a model to invent tasks."""
    from orchestrator_agent import default_pending_tasks_provider
    from storage.projects import ProjectRepository
    from storage.sqlite import SqliteStore
    from storage.task_store import PlanStore

    store = SqliteStore(":memory:")
    ProjectRepository(store).register_project("demo", ".", description="demo")
    PlanStore(store).replace_plan_tasks(
        "demo",
        [
            {"id": "t1", "title": "Ready", "status": "pending"},
            {"id": "t2", "title": "Blocked by t1", "status": "pending", "depends_on": ["t1"]},
        ],
    )

    pending = default_pending_tasks_provider("demo", store=store)

    assert [task["id"] for task in pending] == ["t1"]
    assert pending[0]["ready"] is True


def test_orchestrator_cannot_reach_repo_ingestion():
    """repo_ingestion is a human-owned master action, not an orchestrator tool."""
    from tools.role_tools import resolve_role_tools

    orchestrator = {tool.name: tool for tool in resolve_role_tools("orchestrator")}
    pipeline_desc = orchestrator["run_pipeline"].description
    assert "repo_ingestion" not in pipeline_desc
    assert "worker_agent" in pipeline_desc
    agent_desc = orchestrator["run_agent"].description
    assert "repo_ingestion" not in agent_desc
    assert "worker" in agent_desc

    # The refusal is enforced, not just documented.
    assert "unknown pipeline 'repo_ingestion'" in orchestrator["run_pipeline"].invoke(
        {"pipeline": "repo_ingestion", "project": "agentic"}
    )
    assert "unknown role 'repo_ingestion'" in orchestrator["run_agent"].invoke(
        {"role": "repo_ingestion", "prompt": "scan the repo"}
    )

    # The master keeps it: the destructive action stays with the human.
    master = {tool.name: tool for tool in resolve_role_tools("master")}
    assert "repo_ingestion" in master["run_pipeline"].description
    assert "repo_ingestion" in master["run_agent"].description


def test_orchestrator_may_delegate_to_the_worker_role():
    """Only the worker role binds tools, so the orchestrator must reach it."""
    from tools.role_tools import resolve_role_tools

    tools = {tool.name: tool for tool in resolve_role_tools("orchestrator")}
    assert "worker" in tools["run_agent"].description
    master = {tool.name: tool for tool in resolve_role_tools("master")}
    assert "worker" not in master["run_agent"].description


class _LoopingToolModel(BaseChatModel):
    """Fake model that requests a tool on every round (never finishes)."""

    @property
    def _llm_type(self) -> str:
        return "looping"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        return ChatResult(
            generations=[
                ChatGeneration(
                    message=AIMessage(
                        content="",
                        tool_calls=[
                            {"name": "noop", "args": {}, "id": "call-loop"}
                        ],
                    )
                )
            ]
        )

    def bind_tools(self, tools, **kwargs):
        return self


def test_orchestrator_tool_budget_exhaustion_is_recoverable():
    """Hitting the tool-round budget halts the pass instead of failing the run."""
    from langchain_core.tools import tool

    from orchestrator_agent import OrchestratorAgent

    @tool("noop")
    def noop() -> str:
        """Do nothing."""
        return "ok"

    seen: list[str] = []

    def provider(project: str):
        seen.append(project)
        return [{"id": "t1"}] if len(seen) == 1 else []

    agent = OrchestratorAgent(
        model=_LoopingToolModel(),
        pending_tasks_provider=provider,
        tools=[noop],
        max_tool_rounds=2,
    )
    result = agent.run("", "proj")

    assert result["ok"] is True
    assert "halted" in " ".join(result["results"]["outputs"])


def test_orchestrator_default_tool_round_budget_is_100():
    from orchestrator_agent import DEFAULT_MAX_TOOL_ROUNDS, OrchestratorAgent

    assert DEFAULT_MAX_TOOL_ROUNDS == 100
    assert OrchestratorAgent(model=object())._max_tool_rounds == 100


def test_release_claimed_tasks_resets_in_progress():
    """An aborted run must not leave a task stuck in in_progress."""
    from orchestrator_agent import release_claimed_tasks
    from storage.projects import ProjectRepository
    from storage.sqlite import SqliteStore
    from storage.task_store import PlanStore

    store = SqliteStore(":memory:")
    ProjectRepository(store).register_project("demo", ".")
    plans = PlanStore(store)
    plans.replace_plan_tasks(
        "demo",
        [
            {"id": "t1", "title": "Claimed", "status": "in_progress"},
            {"id": "t2", "title": "Untouched", "status": "done"},
        ],
    )

    released = release_claimed_tasks("demo", "tool budget exhausted", store=store)

    assert released == ["t1"]
    tasks = {task["id"]: task for task in plans.list_tasks("demo")}
    assert tasks["t1"]["status"] == "pending"
    assert "tool budget exhausted" in tasks["t1"]["notes"]
    assert tasks["t2"]["status"] == "done"


def test_cli_accepts_max_tool_rounds_flag():
    import io

    import orchestrator_agent as oa

    class _NoTelemetry:
        def log(self, *args, **kwargs):
            return None

    stdout = io.StringIO()
    code = oa.main(
        argv=["--project", "proj", "--max-tool-rounds", "7"],
        stdin=io.StringIO(""),
        stdout=stdout,
        model=object(),
        pending_tasks_provider=lambda project: [],
        telemetry=_NoTelemetry(),
    )
    assert code == 0
