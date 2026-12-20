"""Task-tool identity and plan-scoping tests (task-020).

Locks down the ``task_tools`` contract: task dictionaries carry ``task_key``
(surrogate), ``task_id`` (per-plan label) and ``plan_id``; task-scoped
operations require a non-empty ``plan_id``; and ``task_ref`` resolves either
form inside that plan so equal labels in different plans never collide.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from storage.projects import ProjectRepository  # noqa: E402
from storage.sqlite import SqliteStore  # noqa: E402
from storage.task_store import PlanStore  # noqa: E402
from tools import task_tools  # noqa: E402


@pytest.fixture()
def store(tmp_path) -> SqliteStore:
    store = SqliteStore(":memory:")
    repository = ProjectRepository(store)
    for project_id in ("agentic", "vote_social"):
        project_dir = tmp_path / project_id
        project_dir.mkdir(parents=True, exist_ok=True)
        repository.register_project(project_id, project_dir)
    return store


@pytest.fixture()
def plans(store) -> PlanStore:
    return PlanStore(store)


def _seed(plans: PlanStore, plan_id: str, count: int = 2) -> None:
    plans.replace_plan_tasks(
        plan_id,
        [
            {"id": f"task-{index:03d}", "title": f"Task {index}", "status": "pending"}
            for index in range(1, count + 1)
        ],
    )


TASK_SCOPED = ("upsert_tasks", "update_task", "set_task_status", "delete_task", "pending_tasks", "validate")


@pytest.mark.parametrize("operation", TASK_SCOPED)
def test_task_scoped_operations_require_a_plan_id(plans, operation):
    arguments = {
        "upsert_tasks": ("", []),
        "update_task": ("   ", "task-001"),
        "set_task_status": ("", "task-001"),
        "delete_task": ("", "task-001"),
        "pending_tasks": ("",),
        "validate": ("",),
    }[operation]
    result = getattr(task_tools, operation)(plans, *arguments)

    assert result["ok"] is False
    assert "plan_id" in result["error"]


def test_get_plan_and_list_plans_stay_plan_scoped(plans):
    _seed(plans, "agentic")

    plan_result = task_tools.get_plan(plans, "agentic")
    assert plan_result["ok"] is True
    listed = task_tools.list_plans(plans)
    assert listed["ok"] is True
    # register_project creates a plan per registered project.
    assert sorted(plan["id"] for plan in listed["results"]) == ["agentic", "vote_social"]
    assert task_tools.get_plan(plans, "")["ok"] is False


def test_task_dictionaries_carry_task_key_task_id_and_plan_id(plans):
    _seed(plans, "agentic")

    tasks = task_tools.get_plan(plans, "agentic")["results"]["tasks"]
    for task in tasks:
        assert isinstance(task["task_key"], int)
        assert task["task_id"].startswith("task-")
        assert task["plan_id"] == "agentic"
        assert "task_pk" not in task and "task_surrogate_id" not in task

    pending = task_tools.pending_tasks(plans, "agentic")["results"]
    assert all(item["plan_id"] == "agentic" for item in pending)


def test_task_ref_accepts_surrogate_or_label(plans):
    _seed(plans, "agentic")
    task_key = task_tools.get_plan(plans, "agentic")["results"]["tasks"][0]["task_key"]

    by_key = task_tools.set_task_status(plans, "agentic", task_key, status="in_progress")
    by_label = task_tools.set_task_status(plans, "agentic", "task-001", status="done")

    assert by_key["ok"] is True and by_key["results"]["task_key"] == task_key
    assert by_label["ok"] is True and by_label["results"]["task_id"] == "task-001"
    assert by_label["results"]["task_key"] == task_key


def test_equal_labels_in_two_plans_cannot_collide(plans):
    _seed(plans, "agentic")
    _seed(plans, "vote_social")
    agentic = task_tools.get_plan(plans, "agentic")["results"]["tasks"][0]
    vote = task_tools.get_plan(plans, "vote_social")["results"]["tasks"][0]
    assert agentic["task_key"] != vote["task_key"]

    # A surrogate resolved inside the wrong plan is not found.
    wrong = task_tools.set_task_status(plans, "vote_social", agentic["task_key"], status="done")
    assert wrong["ok"] is False

    updated = task_tools.set_task_status(plans, "vote_social", "task-001", status="done")
    assert updated["results"]["task_key"] == vote["task_key"]
    assert task_tools.get_plan(plans, "agentic")["results"]["tasks"][0]["status"] == "pending"


def test_update_task_and_delete_task_delegate_to_plan_store(plans):
    _seed(plans, "agentic")
    updated = task_tools.update_task(plans, "agentic", "task-002", title="Renamed")
    assert updated["ok"] is True and updated["results"]["title"] == "Renamed"

    deleted = task_tools.delete_task(plans, "agentic", "task-002")
    assert deleted["ok"] is True
    remaining = task_tools.get_plan(plans, "agentic")["results"]["tasks"]
    assert [task["task_id"] for task in remaining] == ["task-001"]

    assert task_tools.delete_task(plans, "agentic", "task-404")["ok"] is False


def test_upsert_tasks_returns_task_payloads_and_validate_reports_integrity(plans):
    saved = task_tools.upsert_tasks(
        plans,
        "agentic",
        [
            {"id": "task-001", "title": "First", "status": "pending"},
            {"id": "task-002", "title": "Second", "status": "pending",
             "depends_on": ["task-001"]},
        ],
    )
    assert saved["ok"] is True
    assert [task["task_id"] for task in saved["results"]] == ["task-001", "task-002"]
    assert all(task["plan_id"] == "agentic" for task in saved["results"])

    validation = task_tools.validate(plans, "agentic")
    assert validation["ok"] is True
    assert validation["results"]["task_count"] == 2
