"""Tests for built-in verb handlers (``dag_schema.handlers``)."""

from __future__ import annotations

import pytest

from dag_schema.context import resolve_context
from dag_schema.contract import NodeInvocation, NodeResult
from dag_schema.handlers import (
    builtin_handlers,
    handle_human_review,
    handle_llm_prompt,
    handle_memory_lookup,
    handle_review,
    handle_route,
    handle_skill_lookup,
    handle_sql_query,
    handle_workspace_edit,
)
from dag_schema.types import ContextInjection
from dag_schema.verbs import list_verbs


def make_invocation(
    node_id="n",
    verb="route",
    args=None,
    state=None,
    context=(),
    services=None,
):
    return NodeInvocation(
        node_id=node_id,
        verb=verb,
        args=args or {},
        state=state or {},
        context=resolve_context(context),
        services=services or {},
    )


def test_builtin_handlers_cover_all_verbs():
    handlers = builtin_handlers()
    assert set(handlers) == set(list_verbs())
    for handler in handlers.values():
        assert callable(handler)


# ---------------------------------------------------------------------------
# llm_prompt
# ---------------------------------------------------------------------------
def test_llm_prompt_renders_context_and_calls_llm():
    captured = {}

    def fake_llm(messages, role, args):
        captured["messages"] = messages
        captured["role"] = role
        return "the answer"

    inv = make_invocation(
        verb="llm_prompt",
        args={"role": "coder", "output_state_key": "answer"},
        context=(
            ContextInjection(text="SYSTEM", role="system_prompt"),
            ContextInjection(text="USER", role="context"),
        ),
        services={"llm": fake_llm},
    )
    result = handle_llm_prompt(inv)
    assert isinstance(result, NodeResult)
    assert result.update["answer"] == "the answer"
    assert captured["role"] == "coder"
    assert "SYSTEM" in captured["messages"][0][1]
    assert "USER" in captured["messages"][0][1]


def test_llm_prompt_without_llm_service_degrades():
    inv = make_invocation(verb="llm_prompt", args={"role": "coder"})
    result = handle_llm_prompt(inv)
    assert result.update == {}
    assert any("no 'llm' service" in line for line in result.logs)


def test_llm_prompt_uses_prompt_template():
    captured = {}

    def fake_llm(messages, role, args):
        captured["text"] = messages[0][1]
        return "ok"

    inv = make_invocation(
        verb="llm_prompt",
        args={"role": "coder", "prompt_template": "TEMPLATE BODY"},
        services={"llm": fake_llm},
    )
    handle_llm_prompt(inv)
    assert "TEMPLATE BODY" in captured["text"]


# ---------------------------------------------------------------------------
# memory_lookup
# ---------------------------------------------------------------------------
class FakeMemory:
    def __init__(self, memories):
        self.memories = memories
        self.calls = []

    def retrieve_for_task(self, task_spec, *, project, top_k, min_similarity):
        self.calls.append((task_spec, project, top_k, min_similarity))
        return self.memories


def test_memory_lookup_retrieves_and_formats():
    memory = FakeMemory([{"category": "convention", "summary": "use pytest"}])
    inv = make_invocation(
        verb="memory_lookup",
        args={"top_k": 3},
        state={"current_task": {"id": "t1"}},
        services={"memory": memory},
    )
    result = handle_memory_lookup(inv)
    assert result.update["retrieved_memories"] == memory.memories
    assert "use pytest" in result.update["memory_context"]
    assert memory.calls[0][2] == 3


def test_memory_lookup_without_service():
    inv = make_invocation(verb="memory_lookup", state={"current_task": {}})
    result = handle_memory_lookup(inv)
    assert result.update["retrieved_memories"] == []
    assert result.update["memory_context"] == ""


def test_memory_lookup_custom_output_key():
    memory = FakeMemory([])
    inv = make_invocation(
        verb="memory_lookup",
        args={"output_state_key": "recall"},
        services={"memory": memory},
    )
    result = handle_memory_lookup(inv)
    assert "recall" in result.update


# ---------------------------------------------------------------------------
# sql_query
# ---------------------------------------------------------------------------
class FakeStore:
    def __init__(self):
        self.executed = []
        self.queried = []

    def execute(self, statement, params):
        self.executed.append((statement, params))
        return 1

    def query(self, statement, params):
        self.queried.append((statement, params))
        return [{"id": "t1"}]


def test_sql_query_read_mode():
    store = FakeStore()
    inv = make_invocation(
        verb="sql_query",
        args={"statement": "SELECT 1", "output_state_key": "rows"},
        services={"store": store},
    )
    result = handle_sql_query(inv)
    assert result.update["rows"] == [{"id": "t1"}]
    assert store.queried and not store.executed


def test_sql_query_write_mode():
    store = FakeStore()
    inv = make_invocation(
        verb="sql_query",
        args={"statement": "UPDATE x", "mode": "write"},
        services={"store": store},
    )
    handle_sql_query(inv)
    assert store.executed and not store.queried


def test_sql_query_without_store():
    inv = make_invocation(verb="sql_query", args={"statement": "SELECT 1"})
    result = handle_sql_query(inv)
    assert result.update == {}
    assert any("no 'store' service" in line for line in result.logs)


# ---------------------------------------------------------------------------
# workspace_edit
# ---------------------------------------------------------------------------
class FakeWorkspace:
    def __init__(self):
        self.prompts = []

    def edit(self, invocation, prompt=None):
        self.prompts.append(prompt)
        return "edited"

    def diff(self, invocation):
        return "diff --git a b"


def test_workspace_edit_requires_task():
    inv = make_invocation(verb="workspace_edit", state={})
    result = handle_workspace_edit(inv)
    assert result.update == {}
    assert any("no active task" in line for line in result.logs)


def test_workspace_edit_runs_and_returns_diff():
    inv = make_invocation(
        verb="workspace_edit",
        state={"current_task_id": "t1", "attempt_count": 1},
        services={"workspace": FakeWorkspace()},
    )
    result = handle_workspace_edit(inv)
    assert result.update["attempt_count"] == 2
    assert result.update["diff"] == "diff --git a b"
    assert result.update["validation_output"] == "edited"


def test_workspace_edit_uses_validation_runner():
    inv = make_invocation(
        verb="workspace_edit",
        args={"validation_runner": lambda invocation: "VALIDATION OK"},
        state={"current_task_id": "t1"},
        services={"workspace": FakeWorkspace()},
    )
    result = handle_workspace_edit(inv)
    assert result.update["validation_output"] == "VALIDATION OK"


def test_workspace_edit_without_service():
    inv = make_invocation(verb="workspace_edit", state={"current_task_id": "t1"})
    result = handle_workspace_edit(inv)
    assert result.update == {}


# ---------------------------------------------------------------------------
# review
# ---------------------------------------------------------------------------
def test_review_fallback_rejects_empty_diff():
    inv = make_invocation(verb="review", state={"diff": "", "attempt_count": 1})
    result = handle_review(inv)
    assert result.update["review_status"] == "REJECTED"


def test_review_fallback_approves_clean_diff():
    inv = make_invocation(
        verb="review",
        state={"diff": "diff --git", "validation_output": "all good", "attempt_count": 1},
    )
    result = handle_review(inv)
    assert result.update["review_status"] == "APPROVED"


def test_review_fallback_blocks_after_max_attempts():
    inv = make_invocation(
        verb="review",
        args={"max_attempts": 3},
        state={"diff": "", "attempt_count": 3},
    )
    result = handle_review(inv)
    assert result.update["review_status"] == "BLOCKED"


def test_review_uses_reviewer_service():
    inv = make_invocation(
        verb="review",
        services={
            "reviewer": lambda invocation, prompt=None: NodeResult(
                update={"review_status": "APPROVED"}
            )
        },
    )
    result = handle_review(inv)
    assert result.update["review_status"] == "APPROVED"


# ---------------------------------------------------------------------------
# route
# ---------------------------------------------------------------------------
def test_route_has_no_side_effects():
    result = handle_route(make_invocation(verb="route"))
    assert result.update == {}
    assert result.route is None


# ---------------------------------------------------------------------------
# human_review
# ---------------------------------------------------------------------------
def test_human_review_auto_approves_without_interrupt():
    inv = make_invocation(verb="human_review", state={"grooming_report": "report"})
    result = handle_human_review(inv)
    assert result.update["groomer_approved"] is True


def test_human_review_uses_interrupt_service():
    inv = make_invocation(
        verb="human_review",
        state={"grooming_report": "report"},
        services={"interrupt": lambda payload: "reject please"},
    )
    result = handle_human_review(inv)
    assert result.update["groomer_approved"] is False
    assert result.update["groomer_feedback"] == "reject please"


def test_human_review_custom_state_keys():
    inv = make_invocation(
        verb="human_review",
        args={"report_state_key": "r", "approve_state_key": "ok"},
        state={"r": "x"},
        services={"interrupt": lambda payload: "accept"},
    )
    result = handle_human_review(inv)
    assert result.update["ok"] is True


# ---------------------------------------------------------------------------
# skill_lookup
# ---------------------------------------------------------------------------
class FakeSkill:
    def __init__(self, skill_id):
        self.skill_id = skill_id


def test_skill_lookup_infers_skills():
    inv = make_invocation(
        verb="skill_lookup",
        state={"current_task": {"id": "t1"}},
        services={"skills": lambda task_spec, skills_dir=None: [FakeSkill("sqlite")]},
    )
    result = handle_skill_lookup(inv)
    assert result.update["suggested_skills"] == ["sqlite"]


def test_skill_lookup_without_service():
    inv = make_invocation(verb="skill_lookup", state={"current_task": {}})
    result = handle_skill_lookup(inv)
    assert result.update["suggested_skills"] == []
