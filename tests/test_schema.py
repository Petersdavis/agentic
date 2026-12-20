"""Schema expectations for the migrated database (task-016).

The expectations follow ``docs/decisions/0005-canonical-task-identity-and-child-references.md``
(surrogate ``task_pk`` identity, per-plan label uniqueness, composite child
foreign keys), ``docs/decisions/0006-plan-completion-and-plan-scoped-artifact-names.md``
(derived completion view) and
``docs/decisions/0007-plans-project-foreign-key.md`` (``plans.project`` FK).
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from storage.schema import (  # noqa: E402
    EXPECTED_TABLES,
    V6_PLANS_TABLE_DDL,
    V6_TASKS_TABLE_DDL,
    V6_TASK_DEPENDENCIES_TABLE_DDL,
    V6_TASK_NOTES_TABLE_DDL,
)
from storage.sqlite import SqliteStore  # noqa: E402

#: Tables whose DDL migration v6 changes, keyed to the published constant.
EXPECTED_TABLE_DDL = {
    "plans": V6_PLANS_TABLE_DDL,
    "tasks": V6_TASKS_TABLE_DDL,
    "task_dependencies": V6_TASK_DEPENDENCIES_TABLE_DDL,
    "task_notes": V6_TASK_NOTES_TABLE_DDL,
}

#: Columns of the v6 ``tasks`` table, in order.
EXPECTED_TASKS_COLUMNS = [
    ("task_pk", "INTEGER"),
    ("plan_id", "TEXT"),
    ("task_id", "TEXT"),
    ("position", "INTEGER"),
    ("title", "TEXT"),
    ("phase", "TEXT"),
    ("status", "TEXT"),
    ("requirements_json", "TEXT"),
    ("context_json", "TEXT"),
    ("notes", "TEXT"),
    ("metadata_json", "TEXT"),
    ("created_at", "TEXT"),
    ("updated_at", "TEXT"),
]


@pytest.fixture()
def migrated(tmp_path) -> SqliteStore:
    return SqliteStore(tmp_path / "schema.db")


def _normalize(sql: str) -> str:
    """Normalize DDL text so quoting and trailing punctuation do not matter."""
    collapsed = re.sub(r"\s+", " ", sql or "").strip().rstrip(";")
    collapsed = re.sub(r"\s+", " ", collapsed.replace('"', ""))
    return collapsed.replace("IF NOT EXISTS ", "")


def test_every_expected_table_exists_and_is_strict(migrated):
    with migrated.connection() as connection:
        tables = {
            row["name"]: row["sql"]
            for row in connection.execute(
                "SELECT name, sql FROM sqlite_master WHERE type = 'table';"
            )
        }
    for table in EXPECTED_TABLES:
        if table == "schema_migrations":
            continue
        assert table in tables, f"{table} is missing"
        assert tables[table].upper().rstrip().endswith("STRICT"), table


def test_migrated_v6_tables_match_the_published_ddl(migrated):
    with migrated.connection() as connection:
        for table, expected_ddl in EXPECTED_TABLE_DDL.items():
            row = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?;",
                (table,),
            ).fetchone()
            assert row is not None, f"{table} is missing"
            assert _normalize(row["sql"]) == _normalize(expected_ddl), table


def test_tasks_table_exposes_surrogate_label_and_plan_id(migrated):
    with migrated.connection() as connection:
        columns = [
            (row["name"], row["type"])
            for row in connection.execute("PRAGMA table_info(tasks);")
        ]
        primary_key = [
            row["name"]
            for row in connection.execute("PRAGMA table_info(tasks);")
            if row["pk"]
        ]
    assert columns == EXPECTED_TASKS_COLUMNS
    assert primary_key == ["task_pk"]


def test_tasks_no_longer_uses_the_legacy_composite_primary_key(migrated):
    with migrated.connection() as connection:
        row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'tasks';"
        ).fetchone()
    ddl = _normalize(row["sql"])
    assert "PRIMARY KEY (plan_id, id)" not in ddl
    assert "UNIQUE (plan_id, task_id)" in ddl
    assert "UNIQUE (plan_id, task_pk)" in ddl


@pytest.mark.parametrize("child", ["task_dependencies", "task_notes"])
def test_child_tables_reference_the_task_surrogate_and_cascade(migrated, child):
    assert "REFERENCES tasks(plan_id, task_pk) ON DELETE CASCADE" in (
        _normalize(EXPECTED_TABLE_DDL[child])
    )
    with migrated.connection() as connection:
        rows = connection.execute(f"PRAGMA foreign_key_list({child});").fetchall()
    # A composite foreign key yields one row per column; group by its id.
    grouped: dict[int, list] = {}
    for row in rows:
        grouped.setdefault(int(row["id"]), []).append(row)
    task_keys = [group for group in grouped.values() if group[0]["table"] == "tasks"]
    assert task_keys, f"{child} has no foreign key to tasks"
    for group in task_keys:
        origin_columns = {row["from"] for row in group}
        target_columns = {row["to"] for row in group}
        assert origin_columns <= {"plan_id", "task_pk", "depends_on_pk"}
        assert origin_columns - {"plan_id"} <= {"task_pk", "depends_on_pk"}
        assert target_columns == {"plan_id", "task_pk"}
        assert all(row["on_delete"] == "CASCADE" for row in group)


def test_plans_project_is_a_foreign_key_and_plans_has_no_status_column(migrated):
    with migrated.connection() as connection:
        columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(plans);")
        }
        foreign_keys = [
            (row["table"], row["from"], row["to"], row["on_delete"])
            for row in connection.execute("PRAGMA foreign_key_list(plans);")
        ]
    assert "status" not in columns
    assert "completed_at" not in columns
    assert ("projects", "project", "id", "CASCADE") in foreign_keys


def test_deleting_a_project_cascades_to_its_plans(migrated):
    with migrated.transaction() as connection:
        connection.execute(
            "INSERT INTO projects (id, name, path) VALUES ('p1', 'p1', '/tmp/p1');"
        )
        connection.execute("INSERT INTO plans (id, project) VALUES ('pl1', 'p1');")
        connection.execute(
            "INSERT INTO tasks (plan_id, task_id, position, title) "
            "VALUES ('pl1', 'task-001', 0, 'first');"
        )
    with migrated.transaction() as connection:
        connection.execute("DELETE FROM projects WHERE id = 'p1';")
    with migrated.connection() as connection:
        assert connection.execute("SELECT COUNT(*) FROM plans;").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM tasks;").fetchone()[0] == 0
