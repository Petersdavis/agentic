"""Pipeline task-payload identity tests (task-020).

The worker, reviewer, and merge pipelines must carry ``task_key`` (surrogate),
``task_id`` (per-plan label) and ``plan_id`` through payload preparation, so
every stage reasons about the same plan-scoped identity.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from pipelines.merge_agent import MergeAgent  # noqa: E402
from pipelines.review_agent import ReviewAgent  # noqa: E402
from pipelines.worker_agent import WorkerAgent  # noqa: E402
from tools.task_tools import task_payload  # noqa: E402

IDENTITY = {"task_key": 42, "task_id": "task-007", "plan_id": "agentic"}


def test_task_payload_normalizes_surrogate_and_label_keys():
    payload = task_payload(
        {
            "id": "task-007",
            "task_pk": 42,
            "task_surrogate_id": 42,
            "plan_id": "agentic",
            "title": "Work",
        }
    )
    assert payload["task_key"] == 42
    assert payload["task_id"] == "task-007"
    assert payload["id"] == "task-007"
    assert payload["plan_id"] == "agentic"
    assert "task_pk" not in payload and "task_surrogate_id" not in payload


def test_task_payload_is_idempotent_and_keeps_the_label_alias():
    original = dict(IDENTITY, id="task-007", title="Work")
    once = task_payload(original)
    assert once == original
    assert task_payload(once) == once


def _worker_prompt() -> str:
    return json.dumps(
        {
            "task": dict(IDENTITY, id="task-007", title="Work"),
            "workspace": "/tmp/ws",
            "container": "agentic-pdm:latest",
            "context": [],
        }
    )


def _review_prompt() -> str:
    return json.dumps(
        {
            "task": dict(IDENTITY, id="task-007", title="Work"),
            "workspace": "/tmp/ws",
            "container": "agentic-pdm:latest",
            "diff": "",
            "validation": [],
        }
    )


def _merge_prompt() -> str:
    return json.dumps(
        {
            "task": dict(IDENTITY, id="task-007", title="Work"),
            "workspace": "/tmp/repo",
            "branch": "task/agentic/task-007",
            "base_branch": "main",
            "decision": "approve",
            "review": {"decision": "approve", "feedback": "ok"},
        }
    )


def _prepare(agent, state: dict) -> dict:
    return agent.prepare_node(state)


@pytest.mark.parametrize(
    "builder, prompt_factory",
    [
        (WorkerAgent, _worker_prompt),
        (ReviewAgent, _review_prompt),
        (MergeAgent, _merge_prompt),
    ],
)
def test_prepare_preserves_plan_scoped_task_identity(builder, prompt_factory):
    agent = builder(model=object())
    state = {"prompt": prompt_factory(), "project": "agentic", "errors": []}

    prepared = _prepare(agent, state)

    assert not prepared.get("errors"), prepared.get("errors")
    task = prepared["task"]
    assert task["task_key"] == IDENTITY["task_key"]
    assert task["task_id"] == IDENTITY["task_id"]
    assert task["plan_id"] == IDENTITY["plan_id"]
    assert task["title"] == "Work"


@pytest.mark.parametrize(
    "builder, prompt_factory",
    [
        (WorkerAgent, _worker_prompt),
        (ReviewAgent, _review_prompt),
        (MergeAgent, _merge_prompt),
    ],
)
def test_prepare_accepts_a_surrogate_only_task(builder, prompt_factory):
    """A payload carrying only ``task_pk`` still yields the canonical keys."""
    payload = json.loads(prompt_factory())
    payload["task"] = {"task_pk": 42, "id": "task-007", "plan_id": "agentic", "title": "Work"}
    agent = builder(model=object())

    prepared = _prepare(
        agent, {"prompt": json.dumps(payload), "project": "agentic", "errors": []}
    )

    assert not prepared.get("errors"), prepared.get("errors")
    assert prepared["task"]["task_key"] == 42
    assert prepared["task"]["task_id"] == "task-007"
    assert prepared["task"]["plan_id"] == "agentic"
