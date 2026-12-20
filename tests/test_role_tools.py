"""Tests for role-specific tool sets and the shared tool-calling loop."""

from __future__ import annotations

import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from langchain_core.language_models.chat_models import BaseChatModel  # noqa: E402
from langchain_core.messages import AIMessage, SystemMessage  # noqa: E402
from langchain_core.outputs import ChatGeneration, ChatResult  # noqa: E402
from langchain_core.tools import tool  # noqa: E402

from storage.sqlite import bootstrap_store  # noqa: E402
from storage.task_store import PlanStore  # noqa: E402
from tool_loop import execute_tool_calls, run_tool_loop  # noqa: E402
from tools.role_tools import resolve_role_tools  # noqa: E402


def _names(tools) -> set[str]:
    return {item.name for item in tools}


def test_roles_that_forbid_tools_get_none():
    store = bootstrap_store(":memory:")
    for role in ("task_chunker", "task_groomer", "file_summary"):
        assert resolve_role_tools(role, store=store) == []


def test_task_manager_tools_match_role_contract():
    store = bootstrap_store(":memory:")
    names = _names(resolve_role_tools("task_manager", store=store))
    assert {
        "get_plan",
        "list_plans",
        "upsert_plan",
        "upsert_tasks",
        "update_task",
        "set_task_status",
        "delete_task",
        "pending_tasks",
        "validate_plan",
        "execute_sql",
        "read_file",
        "list_files",
        "search_text",
    } <= names
    assert "write_file" not in names


def test_memory_manager_tools_match_role_contract(fake_embedder):
    store = bootstrap_store(":memory:")
    tools = {
        t.name: t
        for t in resolve_role_tools(
            "memory_manager", store=store, embedder=fake_embedder
        )
    }
    assert {
        "create_memory",
        "update_memory",
        "query_memory",
        "delete_memories_by_type",
        "inspect_provenance",
        "memory_summary_by_type",
        "execute_sql",
    } <= set(tools)
    assert "upsert_tasks" not in tools

    created = tools["create_memory"].invoke(
        {"content": '{"name": "mod", "description": "d"}', "project": "p1"}
    )
    assert '"ok": true' in created
    listed = tools["query_memory"].invoke({"project": "p1"})
    assert '"ok": true' in listed


def test_task_manager_can_persist_tasks():
    from storage.projects import ProjectRepository

    store = bootstrap_store(":memory:")
    ProjectRepository(store).register_project("agentic", ".")
    tools = {t.name: t for t in resolve_role_tools("task_manager", store=store)}
    result = tools["upsert_tasks"].invoke(
        {
            "plan_id": "agentic",
            "tasks": [
                {
                    "id": "task-001",
                    "title": "First",
                    "status": "pending",
                    "requirements": ["do it"],
                }
            ],
        }
    )
    assert '"ok": true' in result
    plan = PlanStore(store).get_plan("agentic")
    assert plan is not None
    assert PlanStore(store).list_tasks("agentic")[0]["id"] == "task-001"


def test_worker_and_reviewer_tools_match_role_contract():
    store = bootstrap_store(":memory:")
    worker = _names(resolve_role_tools("worker", store=store))
    assert {
        "read_file",
        "write_file",
        "git_status",
        "git_diff",
        "git_commit",
        "execute_command",
        "docker_exec",
        "create_memory",
        "todo_write",
    } <= worker
    assert "run_pipeline" not in worker

    reviewer = _names(resolve_role_tools("reviewer", store=store))
    assert {
        "read_file",
        "git_diff",
        "execute_command",
        "create_memory",
        "update_task",
        "set_task_status",
    } <= reviewer
    assert "write_file" not in reviewer
    assert "git_commit" not in reviewer


def test_repo_ingestion_and_expounder_tools():
    store = bootstrap_store(":memory:")
    ingestion = _names(resolve_role_tools("repo_ingestion", store=store))
    assert {
        "read_file",
        "list_files",
        "search_text",
        "create_memory",
        "query_memory",
        "memory_summary_by_type",
    } <= ingestion
    assert "write_file" not in ingestion

    expounder = _names(resolve_role_tools("task_expounder", store=store))
    assert expounder == {"query_memory"}


class _ScriptedModel(BaseChatModel):
    responses: list
    received: list = []

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.received.append(list(messages))
        return ChatResult(generations=[ChatGeneration(message=self.responses.pop(0))])


def test_run_tool_loop_executes_tools_and_returns_final_reply():
    calls = []

    @tool
    def ping(x: str) -> str:
        """Ping tool."""
        calls.append(x)
        return f"pong:{x}"

    model = _ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[{"name": "ping", "args": {"x": "a"}, "id": "1"}],
            ),
            AIMessage(content="done: pong:a"),
        ]
    )
    response = run_tool_loop(
        model,
        [SystemMessage(content="sys")],
        tools=[ping],
        max_rounds=3,
    )
    assert response.content == "done: pong:a"
    assert calls == ["a"]


def test_run_tool_loop_reports_unknown_tool():
    model = _ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[{"name": "missing", "args": {}, "id": "1"}],
            ),
            AIMessage(content="handled"),
        ]
    )
    response = run_tool_loop(model, [], tools=[], max_rounds=3)
    assert response.content == "handled"
    tool_messages = [
        message
        for message in model.received[-1]
        if type(message).__name__ == "ToolMessage"
    ]
    assert "not available" in tool_messages[0].content


def test_execute_tool_calls_returns_messages_per_call():
    @tool
    def echo(text: str) -> str:
        """Echo."""
        return text

    results = execute_tool_calls(
        {"echo": echo},
        [
            {"name": "echo", "args": {"text": "hi"}, "id": "a"},
            {"name": "missing", "args": {}, "id": "b"},
        ],
    )
    assert [m.tool_call_id for m in results] == ["a", "b"]
    assert results[0].content == "hi"
    assert "not available" in results[1].content
