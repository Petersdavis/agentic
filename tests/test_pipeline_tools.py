"""Tests for tool binding in layer-1 pipelines and the merge agent.

``worker_agent``, ``review_agent``, and ``merge_agent`` every bind a role tool
set and loop until the model stops requesting tools. The merge agent must only
run on an explicit orchestrator approval decision.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from langchain_core.language_models.chat_models import BaseChatModel  # noqa: E402
from langchain_core.messages import AIMessage  # noqa: E402
from langchain_core.outputs import ChatGeneration, ChatResult  # noqa: E402
from langchain_core.tools import tool  # noqa: E402

from pipelines.merge_agent import (  # noqa: E402
    MergeAgent,
    build_merge_prompt,
    parse_merge_result,
    run_pipeline as run_merge,
)
from pipelines.review_agent import ReviewAgent  # noqa: E402
from pipelines.worker_agent import WorkerAgent  # noqa: E402
from storage.sqlite import SqliteStore  # noqa: E402


class ScriptedToolModel(BaseChatModel):
    """Fake model that binds tools and returns scripted messages in order."""

    responses: list
    bound: list = []

    @property
    def _llm_type(self) -> str:
        return "scripted-tool"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        if not self.responses:
            raise AssertionError("model invoked more times than expected")
        return ChatResult(generations=[ChatGeneration(message=self.responses.pop(0))])

    def bind_tools(self, tools, **kwargs):
        self.bound = list(tools)
        return self


def _tool_call(name: str, args: dict, call_id: str = "call-1") -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


def test_worker_pipeline_binds_workspace_role_tools(tmp_path: Path) -> None:
    agent = WorkerAgent(store=SqliteStore(":memory:"))
    names = {tool.name for tool in agent._resolve_tools({"workspace": str(tmp_path)})}
    assert {"write_file", "read_file", "git_commit", "execute_command"} <= names


def test_review_pipeline_binds_reviewer_role_tools(tmp_path: Path) -> None:
    agent = ReviewAgent(store=SqliteStore(":memory:"))
    names = {tool.name for tool in agent._resolve_tools({"workspace": str(tmp_path)})}
    assert {"read_file", "git_diff", "set_task_status"} <= names
    assert "write_file" not in names


def test_worker_pipeline_executes_requested_tool(tmp_path: Path) -> None:
    calls: list[str] = []

    @tool("record_work")
    def record_work(note: str) -> str:
        """Record work."""
        calls.append(note)
        return "recorded"

    model = ScriptedToolModel(
        responses=[
            _tool_call("record_work", {"note": "edited app.py"}),
            AIMessage(content="worker finished"),
        ]
    )
    agent = WorkerAgent(model=model, tools=[record_work], store=SqliteStore(":memory:"))
    result = agent.run(
        json.dumps({"task": {"id": "t1"}, "workspace": str(tmp_path)}), "proj"
    )
    assert calls == ["edited app.py"]
    assert result["ok"] is True
    assert result["results"]["output"] == "worker finished"


def test_review_pipeline_executes_requested_tool(tmp_path: Path) -> None:
    calls: list[str] = []

    @tool("inspect_diff")
    def inspect_diff() -> str:
        """Inspect the diff."""
        calls.append("diff")
        return "no diff"

    model = ScriptedToolModel(
        responses=[
            _tool_call("inspect_diff", {}),
            AIMessage(content='{"decision": "approve", "summary": "looks good", "feedback": ""}'),
        ]
    )
    agent = ReviewAgent(model=model, tools=[inspect_diff], store=SqliteStore(":memory:"))
    result = agent.run(
        json.dumps({"task": {"id": "t1"}, "workspace": str(tmp_path)}), "proj"
    )
    assert calls == ["diff"]
    assert result["results"]["decision"] == "approve"


def test_merge_pipeline_requires_explicit_approval(tmp_path: Path) -> None:
    result = run_merge(
        json.dumps(
            {
                "task": {"id": "t1"},
                "workspace": str(tmp_path),
                "branch": "task/t1",
            }
        ),
        "proj",
        model=ScriptedToolModel(responses=[]),
        store=SqliteStore(":memory:"),
    )
    assert result["ok"] is False
    assert "approval decision" in result["error"]


def test_merge_pipeline_merges_branch_and_reports_sha(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@t.co"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
    (repo / "a.txt").write_text("a\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
    subprocess.run(["git", "checkout", "-qb", "task/t1"], cwd=repo, check=True)
    (repo / "b.txt").write_text("b\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "task work"], cwd=repo, check=True)
    subprocess.run(["git", "checkout", "-q", "main"], cwd=repo, check=True)

    model = ScriptedToolModel(
        responses=[
            _tool_call(
                "git_merge",
                {"branch": "task/t1", "base_branch": "main", "cwd": str(repo)},
            ),
            AIMessage(
                content=(
                    "Merged 'task/t1' into 'main'.\n"
                    "merge_commit: deadbeef\n"
                    "changed_files:\n  b.txt"
                )
            ),
        ]
    )
    agent = MergeAgent(model=model, store=SqliteStore(":memory:"))
    result = agent.run(
        json.dumps(
            {
                "task": {"id": "t1"},
                "workspace": str(repo),
                "branch": "task/t1",
                "base_branch": "main",
                "decision": "approve",
            }
        ),
        "proj",
    )
    assert result["ok"] is True
    assert result["results"]["merged"] is True
    assert result["results"]["merged_files"] == ["b.txt"]
    assert {tool.name for tool in agent._resolve_tools({"workspace": str(repo)})} >= {
        "git_merge",
        "git_remove_worktree",
        "git_delete_branch",
    }
    log = subprocess.run(
        ["git", "log", "--oneline"], cwd=repo, capture_output=True, text=True
    ).stdout
    assert "Merge task/t1 into main" in log
    assert (repo / "b.txt").exists()


def test_parse_merge_result_detects_failure_without_sha():
    parsed = parse_merge_result("Git merge error: conflict")
    assert parsed["merged"] is False
    assert parsed["merge_commit_sha"] == ""


def test_merge_prompt_names_branches():
    prompt = build_merge_prompt(
        {
            "project": "proj",
            "workspace": "/repo",
            "branch": "task/t1",
            "base_branch": "main",
            "task": {"id": "t1"},
        }
    )
    assert "task/t1" in prompt and "main" in prompt


def test_parse_merge_result_prefers_the_git_merge_tool_output():
    """The sha comes from git_merge output even when the reply only summarises."""
    from pipelines.merge_agent import parse_merge_result

    tool_out = (
        "Merged 'task/t1' into 'main'.\n"
        "merge_commit: abc1234def\n"
        "changed_files:\n  b.txt\n  c.txt"
    )
    parsed = parse_merge_result("Done — the branch is merged into main.", [tool_out])

    assert parsed["merged"] is True
    assert parsed["merge_commit_sha"] == "abc1234def"
    assert parsed["merged_files"] == ["b.txt", "c.txt"]


def test_merge_agent_succeeds_when_only_the_tool_reports_the_sha(tmp_path: Path) -> None:
    """Regression: a summarising reply must not turn a real merge into a failure."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@t.co"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
    (repo / "a.txt").write_text("a\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
    subprocess.run(["git", "checkout", "-qb", "task/t1"], cwd=repo, check=True)
    (repo / "b.txt").write_text("b\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "task work"], cwd=repo, check=True)
    subprocess.run(["git", "checkout", "-q", "main"], cwd=repo, check=True)

    model = ScriptedToolModel(
        responses=[
            _tool_call(
                "git_merge",
                {"branch": "task/t1", "base_branch": "main", "cwd": str(repo)},
            ),
            AIMessage(content="All done: the task branch is merged into main."),
        ]
    )
    agent = MergeAgent(model=model, store=SqliteStore(":memory:"))
    result = agent.run(
        json.dumps(
            {
                "task": {"id": "t1"},
                "workspace": str(repo),
                "branch": "task/t1",
                "base_branch": "main",
                "decision": "approve",
            }
        ),
        "proj",
    )

    assert result["ok"] is True
    assert result["results"]["merged"] is True
    assert len(result["results"]["merge_commit_sha"]) >= 7


def test_run_tool_loop_raises_budget_exceeded() -> None:
    from tool_loop import ToolLoopBudgetExceeded, run_tool_loop

    @tool("noop")
    def noop() -> str:
        """Do nothing."""
        return "ok"

    model = ScriptedToolModel(responses=[_tool_call("noop", {})] * 4)

    try:
        run_tool_loop(model, [("human", "go")], tools=[noop], max_rounds=2)
    except ToolLoopBudgetExceeded as exc:
        assert "2 round" in str(exc)
    else:
        raise AssertionError("expected ToolLoopBudgetExceeded")
