"""Derived plan completion tests (task-019).

Locks down ``docs/decisions/0006-plan-completion-and-plan-scoped-artifact-names.md``:
completion is derived from the tasks of one plan, an empty plan is not
complete, non-canonical statuses never count as complete, and two plans sharing
task labels compute independently.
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


@pytest.fixture()
def plans(tmp_path) -> PlanStore:
    store = SqliteStore(":memory:")
    repository = ProjectRepository(store)
    for project_id in ("agentic", "vote_social"):
        project_dir = tmp_path / project_id
        project_dir.mkdir(parents=True, exist_ok=True)
        repository.register_project(project_id, project_dir)
    return PlanStore(store)


def test_zero_task_plan_is_not_complete(plans):
    plans.upsert_plan("solo", project="agentic")
    summary = plans.plan_completion("solo")

    assert summary["plan_id"] == "solo"
    assert summary["total_tasks"] == 0
    assert summary["is_complete"] is False
    assert summary["status_counts"] == {
        "pending": 0,
        "in_progress": 0,
        "blocked": 0,
        "review": 0,
        "done": 0,
    }


def test_partially_complete_plan_reports_per_status_counts(plans):
    plans.replace_plan_tasks(
        "agentic",
        [
            {"id": "task-001", "title": "done one", "status": "done"},
            {"id": "task-002", "title": "waiting", "status": "review"},
            {"id": "task-003", "title": "queued", "status": "pending"},
        ],
    )
    summary = plans.plan_completion("agentic")

    assert summary["total_tasks"] == 3
    assert summary["is_complete"] is False
    assert summary["status_counts"]["done"] == 1
    assert summary["status_counts"]["review"] == 1
    assert summary["status_counts"]["pending"] == 1


def test_all_done_plan_is_complete(plans):
    plans.replace_plan_tasks(
        "agentic",
        [
            {"id": "task-001", "title": "one", "status": "done"},
            {"id": "task-002", "title": "two", "status": "done"},
        ],
    )
    summary = plans.plan_completion("agentic")

    assert summary["total_tasks"] == 2
    assert summary["is_complete"] is True
    assert summary["status_counts"]["done"] == 2


def test_review_and_blocked_are_not_complete(plans):
    plans.replace_plan_tasks(
        "agentic",
        [
            {"id": "task-001", "title": "one", "status": "review"},
            {"id": "task-002", "title": "two", "status": "blocked"},
        ],
    )
    summary = plans.plan_completion("agentic")

    assert summary["is_complete"] is False
    assert summary["status_counts"]["done"] == 0


def test_non_canonical_status_never_counts_as_complete(plans):
    """A status outside TASK_STATUSES must not be credited as complete.

    ``tasks.status`` carries a CHECK constraint, so a well-formed database
    cannot hold one; this builds a tasks table without the CHECK to exercise
    the view's ``other_count`` / ``is_complete`` rule (ADR 0006).
    """
    from storage.connection import connect_enforced
    from storage.schema import PLAN_COMPLETION_VIEW_SQL, V6_TASKS_TABLE_DDL

    tasks_ddl = V6_TASKS_TABLE_DDL.replace(
        "    status TEXT NOT NULL DEFAULT 'pending'\n"
        "        CHECK (status IN ('pending', 'in_progress', 'blocked', 'review', 'done')),\n",
        "    status TEXT NOT NULL DEFAULT 'pending',\n",
    )
    assert "CHECK (status IN" not in tasks_ddl

    connection = connect_enforced(":memory:")
    try:
        connection.execute(
            "CREATE TABLE plans (id TEXT PRIMARY KEY CHECK (length(trim(id)) > 0)) STRICT;"
        )
        connection.execute(tasks_ddl)
        connection.execute(PLAN_COMPLETION_VIEW_SQL)
        connection.execute("INSERT INTO plans (id) VALUES ('agentic');")
        connection.execute(
            "INSERT INTO tasks (plan_id, task_id, position, title, status) "
            "VALUES ('agentic', 'task-001', 0, 'odd', 'awaiting_signoff');"
        )
        row = connection.execute(
            "SELECT task_count, done_count, other_count, is_complete "
            "FROM plan_completion WHERE plan_id = 'agentic';"
        ).fetchone()
    finally:
        connection.close()

    assert row["task_count"] == 1
    assert row["done_count"] == 0
    assert row["other_count"] == 1
    assert row["is_complete"] == 0


def test_runtime_rejects_a_non_canonical_status(plans):
    plans.replace_plan_tasks("agentic", [{"id": "task-001", "title": "one", "status": "done"}])
    with pytest.raises(Exception):
        with plans.store.connection() as connection:
            connection.execute(
                "UPDATE tasks SET status = 'awaiting_signoff' "
                "WHERE plan_id = 'agentic' AND task_id = 'task-001';"
            )


def test_plans_sharing_task_labels_compute_independently(plans):
    plans.replace_plan_tasks(
        "agentic",
        [
            {"id": "task-001", "title": "agentic one", "status": "done"},
            {"id": "task-002", "title": "agentic two", "status": "done"},
        ],
    )
    plans.replace_plan_tasks(
        "vote_social",
        [
            {"id": "task-001", "title": "vote one", "status": "done"},
            {"id": "task-002", "title": "vote two", "status": "pending"},
        ],
    )

    agentic = plans.plan_completion("agentic")
    vote_social = plans.plan_completion("vote_social")

    assert agentic["is_complete"] is True
    assert vote_social["is_complete"] is False
    assert agentic["total_tasks"] == 2
    assert vote_social["status_counts"]["pending"] == 1


def test_unknown_plan_raises_key_error(plans):
    with pytest.raises(KeyError):
        plans.plan_completion("does_not_exist")


def test_unfinished_plans_are_ordered_by_plan_id(plans):
    plans.replace_plan_tasks("agentic", [{"id": "task-001", "title": "a", "status": "pending"}])
    plans.replace_plan_tasks("vote_social", [{"id": "task-001", "title": "v", "status": "done"}])

    unfinished = plans.unfinished_plans()
    assert [summary["plan_id"] for summary in unfinished] == ["agentic"]
    assert all(summary["is_complete"] is False for summary in unfinished)


def test_no_plans_status_column_exists(plans):
    with plans.store.connection() as connection:
        columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(plans);")
        }
    assert "status" not in columns
