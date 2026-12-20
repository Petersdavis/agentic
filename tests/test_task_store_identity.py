"""PlanStore identity, plan-scoping, cascade, and integrity tests (task-018).

Locks down ``docs/decisions/0005-canonical-task-identity-and-child-references.md``:
a task is identified by the surrogate ``task_pk``, labels are unique per plan,
task operations are scoped by ``plan_id``, deletes cascade, and ``validate``
reports orphaned child rows and plans with a missing project.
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
from storage.task_store import PlanStore, validate_plan  # noqa: E402


def _store_with_projects(tmp_path: Path, *project_ids: str) -> SqliteStore:
    """Return an in-memory store with each project registered on its own path."""
    store = SqliteStore(":memory:")
    repository = ProjectRepository(store)
    for project_id in project_ids:
        project_dir = tmp_path / project_id
        project_dir.mkdir(parents=True, exist_ok=True)
        repository.register_project(project_id, project_dir)
    return store


def _seed(plans: PlanStore, plan_id: str, tasks: list[dict]) -> None:
    plans.replace_plan_tasks(plan_id, tasks, author="test")


def test_task_dictionaries_expose_surrogate_label_and_plan_id(tmp_path):
    store = _store_with_projects(tmp_path, "agentic")
    plans = PlanStore(store)
    _seed(
        plans,
        "agentic",
        [
            {"id": "task-001", "title": "First", "status": "pending"},
            {"id": "task-002", "title": "Second", "status": "pending",
             "depends_on": ["task-001"]},
        ],
    )

    tasks = plans.list_tasks("agentic")
    assert [task["task_id"] for task in tasks] == ["task-001", "task-002"]
    assert [task["id"] for task in tasks] == ["task-001", "task-002"]
    assert all(task["plan_id"] == "agentic" for task in tasks)
    assert all(isinstance(task["task_pk"], int) for task in tasks)
    assert all(task["task_surrogate_id"] == task["task_pk"] for task in tasks)
    assert tasks[0]["task_pk"] != tasks[1]["task_pk"]
    assert tasks[1]["depends_on"] == ["task-001"]

    assert plans.get_plan("agentic") is not None
    fetched = plans.get_task("agentic", tasks[0]["task_pk"])
    assert fetched is not None and fetched["task_id"] == "task-001"


def test_upsert_preserves_surrogates_for_existing_labels_and_assigns_new_ones(tmp_path):
    store = _store_with_projects(tmp_path, "agentic")
    plans = PlanStore(store)
    _seed(
        plans,
        "agentic",
        [
            {"id": "task-001", "title": "First", "status": "pending"},
            {"id": "task-002", "title": "Second", "status": "pending"},
        ],
    )
    before = {task["task_id"]: task["task_pk"] for task in plans.list_tasks("agentic")}

    _seed(
        plans,
        "agentic",
        [
            {"id": "task-001", "title": "First (renamed)", "status": "done"},
            {"id": "task-002", "title": "Second", "status": "pending"},
            {"id": "task-003", "title": "Third", "status": "pending"},
        ],
    )
    after = {task["task_id"]: task["task_pk"] for task in plans.list_tasks("agentic")}

    assert after["task-001"] == before["task-001"]
    assert after["task-002"] == before["task-002"]
    assert after["task-003"] not in before.values()


def test_a_supplied_surrogate_from_another_plan_is_rejected(tmp_path):
    store = _store_with_projects(tmp_path, "agentic", "vote_social")
    plans = PlanStore(store)
    _seed(plans, "vote_social", [{"id": "task-001", "title": "Other", "status": "pending"}])
    foreign_pk = plans.list_tasks("vote_social")[0]["task_pk"]

    with pytest.raises(ValueError):
        plans.upsert_task(
            "agentic",
            {"id": "task-001", "title": "Mine", "task_surrogate_id": foreign_pk},
        )


def test_surrogate_lookup_is_scoped_by_plan_id(tmp_path):
    store = _store_with_projects(tmp_path, "agentic", "vote_social")
    plans = PlanStore(store)
    _seed(plans, "agentic", [{"id": "task-001", "title": "Agentic", "status": "pending"}])
    _seed(plans, "vote_social", [{"id": "task-001", "title": "Vote", "status": "pending"}])

    agentic_pk = plans.list_tasks("agentic")[0]["task_pk"]
    vote_row = plans.list_tasks("vote_social")[0]

    assert plans.get_task("vote_social", agentic_pk) is None
    assert vote_row["task_pk"] != agentic_pk
    assert plans.get_task("agentic", agentic_pk)["title"] == "Agentic"
    assert plans.get_task("vote_social", vote_row["task_pk"])["title"] == "Vote"


def test_status_updates_resolve_through_plan_id_and_surrogate(tmp_path):
    store = _store_with_projects(tmp_path, "agentic")
    plans = PlanStore(store)
    _seed(plans, "agentic", [{"id": "task-001", "title": "First", "status": "pending"}])
    task_pk = plans.list_tasks("agentic")[0]["task_pk"]

    updated = plans.update_task_status(
        "agentic", task_pk, status="done", notes="finished via surrogate"
    )
    assert updated is not None
    assert updated["status"] == "done"
    assert updated["task_id"] == "task-001"

    history = plans.get_task_notes_history("agentic", task_pk)
    assert [note["content"] for note in history] == ["finished via surrogate"]
    assert history[0]["task_pk"] == task_pk


def test_delete_task_removes_child_rows_without_orphans(tmp_path):
    store = _store_with_projects(tmp_path, "agentic")
    plans = PlanStore(store)
    _seed(
        plans,
        "agentic",
        [
            {"id": "task-001", "title": "First", "status": "pending"},
            {"id": "task-002", "title": "Second", "status": "pending",
             "depends_on": ["task-001"]},
        ],
    )
    plans.update_task_status("agentic", "task-001", notes="a note worth keeping")
    task_pk = {t["task_id"]: t["task_pk"] for t in plans.list_tasks("agentic")}["task-001"]

    assert plans.delete_task("agentic", task_pk) is True

    remaining = plans.list_tasks("agentic")
    assert [task["task_id"] for task in remaining] == ["task-002"]
    assert remaining[0]["depends_on"] == []
    assert plans.get_task_notes_history("agentic", "task-002") == []
    report = validate_plan(plans, "agentic")
    assert report["valid"] is True
    assert report["orphaned_task_dependencies"] == []
    assert report["orphaned_task_notes"] == []


def test_validate_reports_orphaned_children_and_missing_projects(tmp_path):
    store = _store_with_projects(tmp_path, "agentic")
    plans = PlanStore(store)
    _seed(plans, "agentic", [{"id": "task-001", "title": "First", "status": "pending"}])

    # Simulate integrity damage the runtime API would refuse to create. The
    # pragma is a no-op inside a transaction, so it is toggled before BEGIN.
    from storage.migrations import foreign_keys_disabled

    with store.connection() as connection:
        with foreign_keys_disabled(connection):
            connection.execute("BEGIN IMMEDIATE;")
            connection.execute(
                "INSERT INTO task_dependencies (plan_id, task_pk, depends_on_pk, dep_order) "
                "VALUES ('agentic', 4242, 4243, 0);"
            )
            connection.execute(
                "INSERT INTO task_notes (plan_id, task_pk, author, content) "
                "VALUES ('agentic', 4242, 'test', 'orphaned note');"
            )
            connection.execute(
                "INSERT INTO plans (id, project) VALUES ('stray_plan', 'ghost_project');"
            )
            connection.commit()

    report = validate_plan(plans, "agentic")
    assert report["valid"] is False
    assert [row["task_pk"] for row in report["orphaned_task_dependencies"]] == [4242]
    assert [row["task_pk"] for row in report["orphaned_task_notes"]] == [4242]
    assert [
        row["plan_id"] for row in report["plans_missing_projects"]
    ] == ["stray_plan"]


def test_plan_gains_no_status_column(tmp_path):
    store = _store_with_projects(tmp_path, "agentic")
    with store.connection() as connection:
        columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(plans);")
        }
    assert "status" not in columns
    assert "completed_at" not in columns
