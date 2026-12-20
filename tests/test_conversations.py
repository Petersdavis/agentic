"""Tests for the in-memory project-to-conversation registry (ADR 0004).

Covers the ``project_id -> thread_id`` mapping (``master:<project_id>``, and
``master:default`` for the no-project bucket), the per-entry metadata and
enumeration, resume-on-switch, the per-project reset, the defensive
thread-scoped master-agent call used by ``build_cli`` (a real ``MasterAgent``
takes the ``send(prompt, thread_id=...)`` path, a chat-only double keeps
working), prompt/summary thread selection, no shared history between projects,
and the telemetry attribution of a turn to its thread and project.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from langchain_core.language_models.chat_models import BaseChatModel  # noqa: E402
from langchain_core.messages import AIMessage  # noqa: E402
from langchain_core.outputs import ChatGeneration, ChatResult  # noqa: E402

from cli.cli import Cli  # noqa: E402
from cli.conversations import (  # noqa: E402
    DEFAULT_THREAD_ID,
    ConversationRegistry,
)
from cli.orchestrator_runner import OrchestratorRunResult  # noqa: E402
from main import build_cli  # noqa: E402
from master_agent import MasterAgent  # noqa: E402
from runtime.project_context import (  # noqa: E402
    ENV_PLAN_ID,
    ENV_PROJECT_ID,
    ENV_PROJECT_ROOT,
    PROJECT_ENV_KEYS,
)


@pytest.fixture(autouse=True)
def _clean_project_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Start and end every test with no ambient ``AGENTIC_PROJECT_*`` context.

    ``export_project_context`` writes ``os.environ`` directly (it is the session
    owner's single writer, ADR 0003), which ``monkeypatch`` cannot undo, so the
    three keys are snapshotted and restored explicitly as well.
    """
    saved = {key: os.environ.get(key) for key in PROJECT_ENV_KEYS}
    for key in PROJECT_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    try:
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


# -- in-file doubles -----------------------------------------------------


class _FakeClock:
    """Controllable clock for the entry timestamps."""

    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _FakeModel(BaseChatModel):
    """Chat model that answers with the next prepared ``AIMessage``."""

    responses: list

    @property
    def _llm_type(self) -> str:
        return "fake"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        return ChatResult(generations=[ChatGeneration(message=self.responses.pop(0))])

    def bind_tools(self, tools, **kwargs):
        return self


class _ThreadAwareAgent:
    """Master-agent double that records the thread id of every turn."""

    def __init__(self) -> None:
        self.turns: List[Tuple[str, Optional[str]]] = []
        self.resets: List[Optional[str]] = []

    def send(self, prompt: str, *, thread_id: Optional[str] = None) -> str:
        self.turns.append((prompt, thread_id))
        return f"reply on {thread_id}"

    def reset(self, *, thread_id: Optional[str] = None) -> None:
        self.resets.append(thread_id)


class _ChatOnlyAgent:
    """Chat-only double, shaped like the shipped orchestrator-CLI fake."""

    def __init__(self) -> None:
        self.prompts: List[str] = []

    def chat(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return "chat reply"


class _FakeProjectRepository:
    """Minimal ``ProjectRepository`` stand-in for ``/project`` validation."""

    def __init__(self, *projects: Tuple[str, str]) -> None:
        self._rows: Dict[str, Dict[str, Any]] = {
            name: {"id": name, "path": path, "plan_id": name}
            for name, path in projects
        }

    def get_project(self, project_id: str) -> Optional[Dict[str, Any]]:
        return self._rows.get(project_id)

    def list_projects(self) -> List[Dict[str, Any]]:
        return sorted(self._rows.values(), key=lambda row: str(row["id"]))


def _project_ids(registry: ConversationRegistry) -> List[Optional[str]]:
    """The projects with a conversation in the session (``None`` = bucket)."""
    return [entry.project_id for entry in registry.conversations()]


def _master_agent(responses: List[AIMessage], **kwargs: Any) -> MasterAgent:
    """A real :class:`MasterAgent` over a fake model with no tools."""
    return MasterAgent(
        model=_FakeModel(responses=list(responses)),
        tools=[],
        system_prompt="test system prompt",
        **kwargs,
    )


def _thread_contents(agent: MasterAgent, thread_id: str) -> List[str]:
    state = agent.app.get_state({"configurable": {"thread_id": thread_id}})
    messages = (getattr(state, "values", None) or {}).get("messages") or []
    return [str(message.content) for message in messages]


# -- the registry itself -------------------------------------------------


def test_thread_id_for_returns_a_master_scoped_id() -> None:
    registry = ConversationRegistry()

    assert registry.thread_id_for("agentic") == "master:agentic"
    assert registry.thread_id_for("vote_social") == "master:vote_social"


def test_thread_id_for_uses_the_default_bucket_for_no_project() -> None:
    registry = ConversationRegistry()

    assert registry.thread_id_for(None) == "master:default"
    assert registry.thread_id_for(None) == DEFAULT_THREAD_ID
    # A blank selector is the default bucket too, never a bare ``master``.
    assert registry.thread_id_for("   ") == "master:default"
    assert registry.thread_id_for("") == "master:default"
    for project_id in ("agentic", None, "", "  "):
        assert registry.thread_id_for(project_id) != "master"


def test_thread_id_for_reuses_one_id_and_entry_per_project() -> None:
    clock = _FakeClock()
    registry = ConversationRegistry(clock=clock)

    first = registry.thread_id_for("agentic")
    clock.advance(5.0)
    second = registry.thread_id_for("agentic")

    assert first == second == "master:agentic"
    entries = registry.conversations()
    assert len(entries) == 1
    assert entries[0].project_id == "agentic"
    assert entries[0].thread_id == "master:agentic"
    assert entries[0].created_at == 1000.0
    assert entries[0].last_used_at == 1005.0


def test_different_projects_get_different_thread_ids() -> None:
    registry = ConversationRegistry()

    alpha = registry.thread_id_for("alpha")
    beta = registry.thread_id_for("beta")
    default = registry.thread_id_for(None)

    assert len({alpha, beta, default}) == 3
    assert _project_ids(registry) == [None, "alpha", "beta"]


def test_conversations_expose_project_ids_thread_ids_and_last_used_at() -> None:
    clock = _FakeClock()
    registry = ConversationRegistry(clock=clock)

    registry.thread_id_for("alpha")
    clock.advance(2.0)
    registry.thread_id_for("beta")
    clock.advance(3.0)
    registry.thread_id_for("alpha")

    listed = [
        (entry.project_id, entry.thread_id, entry.created_at, entry.last_used_at)
        for entry in registry.conversations()
    ]
    assert listed == [
        ("alpha", "master:alpha", 1000.0, 1005.0),
        ("beta", "master:beta", 1002.0, 1002.0),
    ]


def test_reset_drops_only_one_projects_conversation() -> None:
    registry = ConversationRegistry()
    alpha = registry.thread_id_for("alpha")
    beta = registry.thread_id_for("beta")
    default = registry.thread_id_for(None)

    assert registry.reset("alpha") == alpha

    assert registry.conversation("alpha") is None
    assert _project_ids(registry) == [None, "beta"]
    # The other conversations are untouched and still resolve to their ids.
    assert registry.thread_id_for("beta") == beta
    assert registry.thread_id_for(None) == default
    # Resetting an unknown (or already reset) project is a no-op.
    assert registry.reset("alpha") is None
    assert registry.reset("never_seen") is None


def test_reset_calls_the_reset_thread_hook_with_the_dropped_id() -> None:
    dropped: List[str] = []
    registry = ConversationRegistry(reset_thread=dropped.append)
    registry.thread_id_for("alpha")
    registry.thread_id_for("beta")

    registry.reset("alpha")

    assert dropped == ["master:alpha"]
    assert _project_ids(registry) == ["beta"]


# -- the CLI switch ------------------------------------------------------


def test_cli_project_switch_reports_new_then_resumed() -> None:
    outputs: List[str] = []
    cli = Cli(output=outputs.append)

    assert cli.handle_input("/project alpha").output == "active project: alpha"
    assert cli.active_thread_id == "master:alpha"
    assert outputs == ["conversation: master:alpha (new)"]

    assert cli.handle_input("/project beta").output == "active project: beta"
    assert cli.active_thread_id == "master:beta"

    # Switching back resumes the same thread.
    assert cli.handle_input("/project alpha").output == "active project: alpha"
    assert cli.active_thread_id == "master:alpha"
    assert outputs[-1] == "conversation: master:alpha (resumed)"
    assert [entry.thread_id for entry in cli.conversations.conversations()] == [
        "master:alpha",
        "master:beta",
    ]


def test_cli_active_thread_id_is_the_default_bucket_without_a_project() -> None:
    cli = Cli(output=lambda _: None)

    assert cli.active_project is None
    assert cli.active_thread_id == "master:default"
    assert cli.handle_input("/project").output == "active project: <none>"


def test_cli_project_with_registry_keeps_env_and_conversation_in_step() -> None:
    repository = _FakeProjectRepository(("alpha", "/repos/alpha"))
    cli = Cli(output=lambda _: None, project_repository=repository)

    assert cli.handle_input("/project alpha").output == "active project: alpha"

    # ADR 0003 environment context (exported by task-012's single writer) ...
    assert os.environ[ENV_PROJECT_ID] == "alpha"
    assert os.environ[ENV_PROJECT_ROOT] == "/repos/alpha"
    assert os.environ[ENV_PLAN_ID] == "alpha"
    # ... and the ADR 0004 conversation switch happen together.
    assert cli.active_thread_id == "master:alpha"
    assert _project_ids(cli.conversations) == ["alpha"]


def test_cli_rejected_project_does_not_switch_the_conversation() -> None:
    repository = _FakeProjectRepository(("alpha", "/repos/alpha"))
    cli = Cli(output=lambda _: None, project_repository=repository)
    cli.handle_input("/project alpha")

    rejected = cli.handle_input("/project ghost")

    assert "unknown project 'ghost'" in rejected.output
    assert cli.active_project == "alpha"
    assert cli.active_thread_id == "master:alpha"
    assert _project_ids(cli.conversations) == ["alpha"]
    assert os.environ[ENV_PROJECT_ID] == "alpha"


def test_cli_legacy_project_without_repository_still_switches_conversation() -> None:
    cli = Cli(output=lambda _: None)

    assert cli.handle_input("/project demo").output == "active project: demo"

    assert cli.active_thread_id == "master:demo"
    assert _project_ids(cli.conversations) == ["demo"]
    assert ENV_PROJECT_ID not in os.environ


def test_cli_reset_conversation_drops_only_that_project() -> None:
    cli = Cli(output=lambda _: None)
    cli.handle_input("/project alpha")
    cli.handle_input("/project beta")

    assert cli.reset_conversation("alpha") == "master:alpha"

    assert _project_ids(cli.conversations) == ["beta"]
    assert cli.active_project == "beta"


# -- prompt / execute thread selection through build_cli -----------------


def test_build_cli_prompt_uses_the_projects_thread(telemetry: Any) -> None:
    agent = _ThreadAwareAgent()
    cli = build_cli(agent, output=lambda _: None, telemetry=telemetry)

    cli.handle_input("before any project")
    cli.handle_input("/project alpha")
    cli.handle_input("about alpha")
    cli.handle_input("/project beta")
    cli.handle_input("about beta")
    cli.handle_input("/project alpha")
    cli.handle_input("more about alpha")

    assert [(prompt, thread) for prompt, thread in agent.turns] == [
        ("before any project", "master:default"),
        ("about alpha", "master:alpha"),
        ("about beta", "master:beta"),
        ("more about alpha", "master:alpha"),
    ]
    # The session registry holds exactly the three conversations that exist.
    assert [entry.thread_id for entry in cli.conversations.conversations()] == [
        "master:default",
        "master:alpha",
        "master:beta",
    ]


def test_build_cli_execute_summary_uses_the_projects_thread(telemetry: Any) -> None:
    agent = _ThreadAwareAgent()
    cli = build_cli(
        agent,
        output=lambda _: None,
        telemetry=telemetry,
        run_orchestrator=lambda project, prompt: OrchestratorRunResult(
            output="did the work", returncode=0
        ),
    )
    cli.handle_input("/project alpha")
    cli.handle_input("/project beta")
    cli.handle_input("/project alpha")

    result = cli.handle_input("/run finish it")

    assert result.output == "reply on master:alpha"
    summary_prompt, summary_thread = agent.turns[-1]
    assert summary_thread == "master:alpha"
    assert "did the work" in summary_prompt
    assert "alpha" in summary_prompt


def test_build_cli_still_works_with_a_chat_only_agent_double(
    telemetry: Any,
) -> None:
    agent = _ChatOnlyAgent()
    cli = build_cli(
        agent,
        output=lambda _: None,
        telemetry=telemetry,
        run_orchestrator=lambda project, prompt: OrchestratorRunResult(
            output="summary input", returncode=0
        ),
    )
    cli.handle_input("/project demo")

    assert cli.handle_input("hello").output == "chat reply"
    assert cli.handle_input("/run go").output == "chat reply"
    assert len(agent.prompts) == 2
    assert "summary input" in agent.prompts[-1]


def test_build_cli_registry_reset_reaches_the_agent_thread(
    telemetry: Any,
) -> None:
    agent = _ThreadAwareAgent()
    cli = build_cli(agent, output=lambda _: None, telemetry=telemetry)
    cli.handle_input("/project alpha")

    assert cli.conversations.reset("alpha") == "master:alpha"

    assert agent.resets == ["master:alpha"]
    assert _project_ids(cli.conversations) == []


# -- no shared history, resume-on-switch (real MasterAgent) --------------


def test_projects_do_not_share_conversation_history() -> None:
    agent = _master_agent(
        [AIMessage("alpha reply"), AIMessage("beta reply"), AIMessage("alpha again")]
    )

    assert agent.send("alpha turn", thread_id="master:alpha") == "alpha reply"
    assert agent.send("beta turn", thread_id="master:beta") == "beta reply"

    alpha_messages = _thread_contents(agent, "master:alpha")
    beta_messages = _thread_contents(agent, "master:beta")
    assert alpha_messages == ["alpha turn", "alpha reply"]
    assert beta_messages == ["beta turn", "beta reply"]

    # Switching back to alpha resumes its history where it left off.
    assert agent.send("alpha follow-up", thread_id="master:alpha") == "alpha again"
    assert _thread_contents(agent, "master:alpha") == [
        "alpha turn",
        "alpha reply",
        "alpha follow-up",
        "alpha again",
    ]
    assert _thread_contents(agent, "master:beta") == ["beta turn", "beta reply"]


def test_build_cli_keeps_the_default_bucket_when_a_project_is_selected(
    telemetry: Any,
) -> None:
    agent = _master_agent([AIMessage("default reply"), AIMessage("alpha reply")])
    cli = build_cli(agent, output=lambda _: None, telemetry=telemetry)

    cli.handle_input("free-form before any project")
    cli.handle_input("/project alpha")
    cli.handle_input("about alpha")

    assert _thread_contents(agent, "master:default") == [
        "free-form before any project",
        "default reply",
    ]
    assert _thread_contents(agent, "master:alpha") == ["about alpha", "alpha reply"]
    assert [entry.thread_id for entry in cli.conversations.conversations()] == [
        "master:default",
        "master:alpha",
    ]


def test_reset_conversation_drops_only_that_projects_agent_history(
    telemetry: Any,
) -> None:
    agent = _master_agent([AIMessage("alpha reply"), AIMessage("beta reply")])
    cli = build_cli(agent, output=lambda _: None, telemetry=telemetry)
    cli.handle_input("/project alpha")
    cli.handle_input("alpha turn")
    cli.handle_input("/project beta")
    cli.handle_input("beta turn")

    assert cli.reset_conversation("alpha") == "master:alpha"

    assert _thread_contents(agent, "master:alpha") == []
    assert _thread_contents(agent, "master:beta") == ["beta turn", "beta reply"]


def test_switching_back_resumes_a_projects_thread_and_history(
    telemetry: Any,
) -> None:
    agent = _master_agent([AIMessage("alpha reply"), AIMessage("beta reply")])
    cli = build_cli(agent, output=lambda _: None, telemetry=telemetry)

    cli.handle_input("/project alpha")
    cli.handle_input("alpha turn")
    assert cli.active_thread_id == "master:alpha"
    cli.handle_input("/project beta")
    cli.handle_input("beta turn")
    cli.handle_input("/project alpha")

    assert cli.active_thread_id == "master:alpha"
    assert cli.conversations.conversation("alpha").thread_id == "master:alpha"
    assert _thread_contents(agent, "master:alpha") == ["alpha turn", "alpha reply"]


# -- telemetry attribution -----------------------------------------------


def test_agent_turn_and_reply_telemetry_carry_thread_and_project(
    telemetry: Any,
) -> None:
    agent = _master_agent(
        [AIMessage("alpha reply"), AIMessage("default reply")], telemetry=telemetry
    )

    agent.send("alpha turn", thread_id="master:alpha")
    agent.send("no project turn", thread_id="master:default")

    project_turn = telemetry.events("agent_turn")[0]
    assert project_turn["project"] == "alpha"
    assert project_turn["thread_id"] == "master:alpha"
    project_reply = telemetry.events("agent_reply")[0]
    assert project_reply["project"] == "alpha"
    assert project_reply["thread_id"] == "master:alpha"

    # The default bucket is attributable to its thread but to no project.
    default_turn = telemetry.events("agent_turn")[1]
    assert default_turn["thread_id"] == "master:default"
    assert "project" not in default_turn
    assert "project" not in telemetry.events("agent_reply")[1]


def test_cli_prompt_telemetry_carries_project_and_thread_id(
    telemetry: Any,
) -> None:
    agent = _ThreadAwareAgent()
    cli = build_cli(agent, output=lambda _: None, telemetry=telemetry)

    cli.handle_input("no project yet")
    cli.handle_input("/project alpha")
    cli.handle_input("about alpha")

    first, second = telemetry.events("cli_prompt")
    assert first["thread_id"] == "master:default"
    assert "project" not in first
    assert second["project"] == "alpha"
    assert second["thread_id"] == "master:alpha"
