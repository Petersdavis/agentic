"""End-to-end acceptance for canonical task identity (task-023).

One self-contained module that exercises the whole contract decided in
``docs/decisions/0005-canonical-task-identity-and-child-references.md`` through
``docs/decisions/0008-direct-sql-foreign-key-enforcement.md``: migration,
identity, integrity, completion, artifact scoping, and the tool contract.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from orchestrator_agent import (  # noqa: E402
    circuit_breaker_branch_name,
    task_branch_name,
    task_worktree_path,
)
from storage.connection import connect_enforced  # noqa: E402
from storage.migrations import (  # noqa: E402
    BUILTIN_MIGRATIONS,
    apply_pending_migrations,
    foreign_keys_disabled,
)
from storage.projects import ProjectRepository  # noqa: E402
from storage.sqlite import SqliteStore, connect  # noqa: E402
from storage.task_store import PlanStore  # noqa: E402
from tools import task_tools  # noqa: E402

PLANS = ("agentic", "vote_social")
SHARED_LABEL = "task-001"


# -- migration acceptance ----------------------------------------------------


def test_v6_migrates_a_legacy_fixture_with_shared_labels(tmp_path):
    db_path = tmp_path / "legacy.db"
    connection = connect(db_path)
    try:
        apply_pending_migrations(
            connection, [m for m in BUILTIN_MIGRATIONS if m.version <= 5]
        )
        with foreign_keys_disabled(connection):
            connection.execute("BEGIN IMMEDIATE;")
            for plan_id in PLANS:
                connection.execute(
                    "INSERT INTO projects (id, name, path) VALUES (?, ?, ?);",
                    (plan_id, plan_id, str(tmp_path / plan_id)),
                )
                connection.execute(
                    "INSERT INTO plans (id, project) VALUES (?, ?);", (plan_id, plan_id)
                )
                connection.execute(
                    "INSERT INTO tasks (plan_id, id, position, title) VALUES "
                    "(?, ?, 0, 'first'), (?, 'task-002', 1, 'second');",
                    (plan_id, SHARED_LABEL, plan_id),
                )
            connection.execute(
                "INSERT INTO task_dependencies (plan_id, task_id, depends_on_id, dep_order) "
                "VALUES ('agentic', 'task-002', 'task-001', 0);"
            )
            connection.execute(
                "INSERT INTO task_notes (plan_id, task_id, author, content) "
                "VALUES ('vote_social', 'task-001', 'test', 'vote note');"
            )
            connection.commit()

        assert apply_pending_migrations(connection, BUILTIN_MIGRATIONS) == 6

        rows = connection.execute(
            "SELECT plan_id, task_id, task_pk FROM tasks ORDER BY plan_id, position;"
        ).fetchall()
        assert [(row["plan_id"], row["task_id"]) for row in rows] == [
            ("agentic", SHARED_LABEL),
            ("agentic", "task-002"),
            ("vote_social", SHARED_LABEL),
            ("vote_social", "task-002"),
        ]
        assert len({row["task_pk"] for row in rows}) == 4
        dependency = connection.execute(
            """
            SELECT t.task_id AS task, dep.task_id AS depends_on
            FROM task_dependencies d
            JOIN tasks t ON t.plan_id = d.plan_id AND t.task_pk = d.task_pk
            JOIN tasks dep ON dep.plan_id = d.plan_id AND dep.task_pk = d.depends_on_pk;
            """
        ).fetchone()
        assert (dependency["task"], dependency["depends_on"]) == ("task-002", SHARED_LABEL)
        note = connection.execute(
            """
            SELECT n.plan_id, t.task_id AS task, n.content
            FROM task_notes n
            JOIN tasks t ON t.plan_id = n.plan_id AND t.task_pk = n.task_pk;
            """
        ).fetchone()
        assert (note["plan_id"], note["task"], note["content"]) == (
            "vote_social",
            SHARED_LABEL,
            "vote note",
        )
        assert connection.execute("PRAGMA foreign_key_check;").fetchall() == []
    finally:
        connection.close()


# -- identity acceptance -----------------------------------------------------


@pytest.fixture()
def plans(tmp_path) -> PlanStore:
    store = SqliteStore(":memory:")
    repository = ProjectRepository(store)
    for plan_id in PLANS:
        project_dir = tmp_path / plan_id
        project_dir.mkdir(parents=True, exist_ok=True)
        repository.register_project(plan_id, project_dir)
    return PlanStore(store)


def _seed_shared_labels(plans: PlanStore) -> None:
    for plan_id in PLANS:
        plans.replace_plan_tasks(
            plan_id,
            [
                {"id": SHARED_LABEL, "title": f"{plan_id} first", "status": "pending"},
                {"id": "task-002", "title": f"{plan_id} second", "status": "pending",
                 "depends_on": [SHARED_LABEL]},
            ],
        )


def test_identity_is_plan_scoped_and_surrogates_are_distinct(plans):
    _seed_shared_labels(plans)

    agentic = plans.get_task("agentic", SHARED_LABEL)
    vote = plans.get_task("vote_social", SHARED_LABEL)

    assert agentic["plan_id"] == "agentic" and vote["plan_id"] == "vote_social"
    assert agentic["task_id"] == vote["task_id"] == SHARED_LABEL
    assert agentic["task_pk"] != vote["task_pk"]
    assert agentic["task_surrogate_id"] == agentic["task_pk"]

    for task in plans.get_plan("agentic") and plans.list_tasks("agentic"):
        assert {"task_surrogate_id", "task_id", "plan_id"} <= set(task)

    assert plans.get_task("agentic", vote["task_pk"]) is None


def test_a_deleted_task_surrogate_is_never_handed_to_another_task(plans):
    _seed_shared_labels(plans)
    before = {t["task_id"]: t["task_pk"] for t in plans.list_tasks("agentic")}

    assert plans.delete_task("agentic", SHARED_LABEL) is True
    assert plans.get_task("agentic", before[SHARED_LABEL]) is None

    plans.upsert_task("agentic", {"id": "task-009", "title": "replacement"})
    replacement = plans.get_task("agentic", "task-009")
    assert replacement["task_pk"] > before[SHARED_LABEL]
    assert replacement["task_pk"] not in before.values()


# -- integrity acceptance ----------------------------------------------------


def test_direct_sql_connection_enforces_foreign_keys_and_cascades(plans):
    with plans.store.connection() as connection:
        assert connection.execute("PRAGMA foreign_keys;").fetchone()[0] == 1

    connection = connect(":memory:")
    try:
        assert connection.execute("PRAGMA foreign_keys;").fetchone()[0] == 1
        connection.execute("CREATE TABLE plans (id TEXT PRIMARY KEY) STRICT;")
        connection.execute(
            "CREATE TABLE tasks ("
            "task_pk INTEGER PRIMARY KEY AUTOINCREMENT,"
            "plan_id TEXT NOT NULL, task_id TEXT NOT NULL,"
            "UNIQUE (plan_id, task_id), UNIQUE (plan_id, task_pk)) STRICT;"
        )
        connection.execute(
            "CREATE TABLE task_notes ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, plan_id TEXT NOT NULL,"
            "task_pk INTEGER NOT NULL, content TEXT NOT NULL,"
            "FOREIGN KEY (plan_id, task_pk) REFERENCES tasks(plan_id, task_pk) "
            "ON DELETE CASCADE) STRICT;"
        )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO task_notes (plan_id, task_pk, content) "
                "VALUES ('agentic', 999, 'missing parent');"
            )
    finally:
        connection.close()

    # Deleting a plan cascades to its tasks and their child rows.
    _seed_shared_labels(plans)
    plans.update_task_status("agentic", SHARED_LABEL, notes="a note")
    with plans.store.transaction() as connection:
        connection.execute("DELETE FROM plans WHERE id = 'agentic';")
        assert connection.execute(
            "SELECT COUNT(*) FROM tasks WHERE plan_id = 'agentic';"
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM task_notes WHERE plan_id = 'agentic';"
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM task_dependencies WHERE plan_id = 'agentic';"
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM tasks WHERE plan_id = 'vote_social';"
        ).fetchone()[0] == 2


# -- completion acceptance ---------------------------------------------------


def test_completing_one_plan_does_not_complete_another(plans):
    _seed_shared_labels(plans)
    for task_id in (SHARED_LABEL, "task-002"):
        plans.update_task_status("agentic", task_id, status="done")

    agentic = plans.plan_completion("agentic")
    vote = plans.plan_completion("vote_social")

    assert agentic["is_complete"] is True
    assert vote["is_complete"] is False
    assert [summary["plan_id"] for summary in plans.unfinished_plans()] == ["vote_social"]
    assert agentic["total_tasks"] == 2 and vote["total_tasks"] == 2

    with plans.store.connection() as connection:
        assert "status" not in {
            row["name"] for row in connection.execute("PRAGMA table_info(plans);")
        }


# -- artifact-scoping acceptance --------------------------------------------


@pytest.mark.parametrize(
    "builder",
    [task_worktree_path, task_branch_name, circuit_breaker_branch_name],
)
def test_artifact_names_differ_across_plans_for_one_label(builder):
    agentic = builder("agentic", SHARED_LABEL)
    vote = builder("vote_social", SHARED_LABEL)

    assert agentic != vote
    assert "agentic" in agentic and "vote_social" in vote
    assert SHARED_LABEL in agentic and SHARED_LABEL in vote
    with pytest.raises(ValueError):
        builder("", SHARED_LABEL)


# -- tool-contract acceptance ------------------------------------------------


def test_task_tools_require_plan_id_and_carry_the_surrogate(plans):
    _seed_shared_labels(plans)

    missing = task_tools.pending_tasks(plans, "")
    assert missing["ok"] is False and "plan_id" in missing["error"]
    assert task_tools.update_task(plans, "", SHARED_LABEL, title="x")["ok"] is False
    assert task_tools.delete_task(plans, "", SHARED_LABEL)["ok"] is False
    assert task_tools.validate(plans, "  ")["ok"] is False

    pending = task_tools.pending_tasks(plans, "agentic")["results"]
    assert pending and all(
        {"task_key", "task_id", "plan_id"} <= set(item) for item in pending
    )
    vote_task = plans.get_task("vote_social", SHARED_LABEL)
    wrong_plan = task_tools.set_task_status(
        plans, "agentic", vote_task["task_pk"], status="done"
    )
    assert wrong_plan["ok"] is False
