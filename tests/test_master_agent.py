"""Tests for the stateful master agent LangGraph conversation."""

from __future__ import annotations

import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from langchain_core.language_models.chat_models import BaseChatModel  # noqa: E402
from langchain_core.messages import AIMessage  # noqa: E402
from langchain_core.outputs import ChatGeneration, ChatResult  # noqa: E402
from langchain_core.tools import tool  # noqa: E402
from langgraph.errors import GraphRecursionError  # noqa: E402

from master_agent import DEFAULT_RECURSION_LIMIT, MasterAgent  # noqa: E402


class FakeModel(BaseChatModel):
    responses: list

    @property
    def _llm_type(self) -> str:
        return "fake"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        return ChatResult(generations=[ChatGeneration(message=self.responses.pop(0))])

    def bind_tools(self, tools, **kwargs):
        return self


def test_conversation_persists_history_across_turns():
    agent = MasterAgent(
        model=FakeModel(responses=[AIMessage("hi there"), AIMessage("you said foo")])
    )
    assert agent.send("hello") == "hi there"
    assert agent.send("foo") == "you said foo"

    state = agent.app.get_state({"configurable": {"thread_id": "master"}})
    messages = state.values["messages"]
    assert [type(m).__name__ for m in messages] == [
        "HumanMessage",
        "AIMessage",
        "HumanMessage",
        "AIMessage",
    ]


def test_tool_call_round_trip():
    @tool
    def ping(x: str) -> str:
        """Ping tool."""
        return f"pong:{x}"

    agent = MasterAgent(
        model=FakeModel(
            responses=[
                AIMessage(
                    content="",
                    tool_calls=[{"name": "ping", "args": {"x": "a"}, "id": "1"}],
                ),
                AIMessage(content="done: pong:a"),
            ]
        ),
        tools=[ping],
    )
    assert agent.send("call ping") == "done: pong:a"

    state = agent.app.get_state({"configurable": {"thread_id": "master"}})
    names = [type(m).__name__ for m in state.values["messages"]]
    assert "ToolMessage" in names


def test_unknown_tool_is_reported_without_crashing():
    agent = MasterAgent(
        model=FakeModel(
            responses=[
                AIMessage(
                    content="",
                    tool_calls=[{"name": "missing", "args": {}, "id": "1"}],
                ),
                AIMessage(content="tool unavailable"),
            ]
        ),
        tools=[],
    )
    assert agent.send("call missing") == "tool unavailable"
    state = agent.app.get_state({"configurable": {"thread_id": "master"}})
    tool_messages = [m for m in state.values["messages"] if type(m).__name__ == "ToolMessage"]
    assert "not available yet" in tool_messages[0].content


def test_reset_clears_thread_history():
    agent = MasterAgent(model=FakeModel(responses=[AIMessage("hi")]))
    agent.send("hello")
    agent.reset()
    state = agent.app.get_state({"configurable": {"thread_id": "master"}})
    assert state.values.get("messages", []) == []


def test_default_recursion_limit_is_250():
    """Pinned to the bumped budget from f91592f ("bumped master agents tool calls")."""
    assert DEFAULT_RECURSION_LIMIT == 250


def test_aborted_tool_loop_is_repaired_before_next_turn():
    @tool
    def ping(x: str) -> str:
        """Ping tool."""
        return f"pong:{x}"

    def tool_call(call_id: str) -> AIMessage:
        return AIMessage(
            content="",
            tool_calls=[{"name": "ping", "args": {"x": "a"}, "id": call_id}],
        )

    agent = MasterAgent(
        model=FakeModel(
            responses=[
                tool_call("call-1"),
                tool_call("call-2"),
                tool_call("call-3"),
                AIMessage("ok"),
            ]
        ),
        tools=[ping],
        recursion_limit=5,
    )

    try:
        agent.send("loop forever")
    except GraphRecursionError:
        pass

    assert agent.send("hello again") == "ok"
    state = agent.app.get_state({"configurable": {"thread_id": "master"}})
    messages = state.values["messages"]
    tool_messages = [m for m in messages if type(m).__name__ == "ToolMessage"]
    assert any(m.tool_call_id == "call-3" for m in tool_messages)
    assert messages[-2].content == "hello again"
    assert messages[-1].content == "ok"
