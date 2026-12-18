"""Tests for the master agent tool registry and tool behaviors."""

from __future__ import annotations

import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from langchain_core.language_models.chat_models import BaseChatModel  # noqa: E402
from langchain_core.messages import AIMessage  # noqa: E402
from langchain_core.outputs import ChatGeneration, ChatResult  # noqa: E402

from master_agent import MasterAgent, default_tools  # noqa: E402
from tools.cli_tools import build_cli_tools  # noqa: E402
from tools.file_tools import build_file_tools  # noqa: E402


class _RecordingModel(BaseChatModel):
    responses: list
    bound_tools: list = []

    @property
    def _llm_type(self) -> str:
        return "recording"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        return ChatResult(generations=[ChatGeneration(message=self.responses.pop(0))])

    def bind_tools(self, tools, **kwargs):
        self.bound_tools = list(tools)
        return self


def test_default_tools_include_file_and_cli_entrypoints():
    names = {tool.name for tool in default_tools()}
    assert {
        "read_file",
        "list_files",
        "search_text",
        "write_file",
        "run_pipeline",
        "run_agent",
    } <= names


def test_master_agent_binds_default_tools_to_model():
    model = _RecordingModel(responses=[AIMessage("ok")])
    agent = MasterAgent(model=model, tools=default_tools())
    agent.send("hello")
    assert model.bound_tools, "master agent must bind its tool schemas to the model"
    assert "read_file" in {tool.name for tool in model.bound_tools}


def test_file_tools_confine_paths_and_block_project_writes(tmp_path):
    repo = tmp_path / "repo"
    (repo / "docs").mkdir(parents=True)
    (repo / "docs" / "note.md").write_text("alpha\nbeta\n", encoding="utf-8")
    (repo / "projects").mkdir()
    (tmp_path / "outside.txt").write_text("secret", encoding="utf-8")

    tools = {tool.name: tool for tool in build_file_tools(root=repo)}

    assert "alpha" in tools["read_file"].invoke({"path": "docs/note.md"})
    assert "outside the repository root" in tools["read_file"].invoke(
        {"path": "../outside.txt"}
    )
    assert "outside the repository root" in tools["write_file"].invoke(
        {"path": "../escape.txt", "content": "nope"}
    )
    assert "projects/**" in tools["write_file"].invoke(
        {"path": "projects/x.md", "content": "nope"}
    )
    assert "docs/note.md" in tools["search_text"].invoke(
        {"pattern": "alpha", "path": "docs"}
    )


def test_cli_tools_validate_entrypoints_and_build_commands(tmp_path):
    (tmp_path / "src" / "pipelines").mkdir(parents=True)
    (tmp_path / "src" / "pipelines" / "task_groomer.py").write_text("", encoding="utf-8")
    (tmp_path / "src" / "pipelines" / "repo_ingestion.py").write_text("", encoding="utf-8")
    (tmp_path / "src" / "roles").mkdir(parents=True)
    (tmp_path / "src" / "roles" / "task_manager.agents.md").write_text("", encoding="utf-8")
    (tmp_path / "src" / "exec_agent.py").write_text("", encoding="utf-8")

    calls = []

    def fake_runner(command, stdin_text, cwd, timeout):
        calls.append((list(command), stdin_text))
        return "exit_code: 0\nstdout:\n{\"ok\": true}"

    tools = {
        tool.name: tool
        for tool in build_cli_tools(
            root=tmp_path,
            pipelines=("task_groomer", "repo_ingestion"),
            roles=("task_manager",),
            runner=fake_runner,
        )
    }

    tools["run_pipeline"].invoke(
        {"pipeline": "task_groomer", "project": "demo", "prompt": "split this"}
    )
    tools["run_pipeline"].invoke(
        {
            "pipeline": "repo_ingestion",
            "project": "demo",
            "dry_run": True,
            "limit_files": 3,
        }
    )
    tools["run_agent"].invoke({"role": "task_manager", "prompt": "list plans"})

    assert calls[0][0][1].endswith("task_groomer.py")
    assert calls[0][0][-2:] == ["--project", "demo"]
    assert calls[0][1] == "split this"
    assert "--dry-run" in calls[1][0]
    assert "--limit-files" in calls[1][0]
    assert calls[2][0][1].endswith("exec_agent.py")
    assert calls[2][0][2].endswith("task_manager.agents.md")

    assert "unknown pipeline" in tools["run_pipeline"].invoke(
        {"pipeline": "nope", "project": "demo", "prompt": "x"}
    )
    assert "requires a non-empty prompt" in tools["run_pipeline"].invoke(
        {"pipeline": "task_groomer", "project": "demo", "prompt": ""}
    )
    assert "unknown role" in tools["run_agent"].invoke(
        {"role": "nobody", "prompt": "hi"}
    )
