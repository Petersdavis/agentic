"""Migration v6 (task identity) tests (task-016).

Covers the contract recorded in
``docs/decisions/0005-canonical-task-identity-and-child-references.md`` and
``docs/decisions/0007-plans-project-foreign-key.md``: the rebuild preserves rows
and per-plan labels, rewrites child rows through the surrogate mapping, runs
idempotently, never reuses a surrogate id, cascades child rows, and rolls back
leaving the v5 shape when a child row cannot be mapped or a leftover row
violates a foreign key.
"""

from __future__ import annotations

import hashlib
import sqlite3
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from storage.connection import connect_enforced  # noqa: E402
from storage.migrations import (  # noqa: E402
    BUILTIN_MIGRATIONS,
    SchemaMigration,
    SchemaMigrationError,
    apply_pending_migrations,
    foreign_keys_disabled,
)
from storage.schema import V6_MIGRATION_SQL  # noqa: E402

#: Checksum of migration v6, pinned so an edit to the SQL is a deliberate act.
PINNED_V6_CHECKSUM = "046c2f9e3b3302c55edf64528214fa5d909595385a9a92bf3f6c477ea3d5313b"

V5_MIGRATIONS = [m for m in BUILTIN_MIGRATIONS if m.version <= 5]


def _migrate(connection: sqlite3.Connection, migrations) -> int:
    return apply_pending_migrations(connection, migrations)


def _seed_v5(connection: sqlite3.Connection) -> None:
    """Seed a v5 database with two plans sharing task labels and child rows."""
    with foreign_keys_disabled(connection):
        connection.execute("BEGIN IMMEDIATE;")
        connection.execute(
            "INSERT INTO projects (id, name, path) VALUES "
            "('agentic', 'agentic', '/tmp/agentic'), "
            "('vote_social', 'vote_social', '/tmp/vote_social');"
        )
        connection.execute(
            "INSERT INTO plans (id, project) VALUES "
            "('agentic', 'agentic'), ('vote_social', 'vote_social');"
        )
        for plan_id in ("agentic", "vote_social"):
            connection.execute(
                "INSERT INTO tasks (plan_id, id, position, title) VALUES "
                "(?, 'task-001', 0, 'first'), (?, 'task-002', 1, 'second');",
                (plan_id, plan_id),
            )
        connection.execute(
            "INSERT INTO task_dependencies (plan_id, task_id, depends_on_id, dep_order) "
            "VALUES ('agentic', 'task-002', 'task-001', 0), "
            "('vote_social', 'task-002', 'task-001', 0);"
        )
        connection.execute(
            "INSERT INTO task_notes (plan_id, task_id, author, content) VALUES "
            "('agentic', 'task-001', 'test', 'agentic note'), "
            "('vote_social', 'task-001', 'test', 'vote note');"
        )
        connection.commit()


@pytest.fixture()
def v5_connection():
    connection = connect_enforced(":memory:")
    _migrate(connection, V5_MIGRATIONS)
    _seed_v5(connection)
    yield connection
    connection.close()


def test_v6_checksum_is_pinned():
    by_version = {m.version: m for m in BUILTIN_MIGRATIONS}
    migration = by_version[6]
    normalized = "\n".join(line.rstrip() for line in migration.sql.strip().splitlines())
    recomputed = hashlib.sha256(
        f"{migration.version}:{migration.name}:{normalized}".encode("utf-8")
    ).hexdigest()
    assert migration.checksum == recomputed == PINNED_V6_CHECKSUM
    assert migration.sql is V6_MIGRATION_SQL
    assert migration.requires_foreign_keys_off is True


def test_v6_preserves_rows_labels_ownership_and_child_relationships(v5_connection):
    assert _migrate(v5_connection, BUILTIN_MIGRATIONS) == 6

    tasks = v5_connection.execute(
        "SELECT plan_id, task_id, task_pk FROM tasks ORDER BY plan_id, position;"
    ).fetchall()
    assert [(row["plan_id"], row["task_id"]) for row in tasks] == [
        ("agentic", "task-001"),
        ("agentic", "task-002"),
        ("vote_social", "task-001"),
        ("vote_social", "task-002"),
    ]
    pks = {row["task_pk"] for row in tasks}
    assert len(pks) == 4

    dependencies = v5_connection.execute(
        """
        SELECT d.plan_id, t.task_id AS task, dep.task_id AS depends_on
        FROM task_dependencies d
        JOIN tasks t ON t.plan_id = d.plan_id AND t.task_pk = d.task_pk
        JOIN tasks dep ON dep.plan_id = d.plan_id AND dep.task_pk = d.depends_on_pk
        ORDER BY d.plan_id;
        """
    ).fetchall()
    assert [(row["plan_id"], row["task"], row["depends_on"]) for row in dependencies] == [
        ("agentic", "task-002", "task-001"),
        ("vote_social", "task-002", "task-001"),
    ]

    notes = v5_connection.execute(
        """
        SELECT n.plan_id, t.task_id AS task, n.content
        FROM task_notes n
        JOIN tasks t ON t.plan_id = n.plan_id AND t.task_pk = n.task_pk
        ORDER BY n.plan_id;
        """
    ).fetchall()
    assert [(row["plan_id"], row["task"], row["content"]) for row in notes] == [
        ("agentic", "task-001", "agentic note"),
        ("vote_social", "task-001", "vote note"),
    ]
    assert v5_connection.execute("PRAGMA foreign_key_check;").fetchall() == []


def test_v6_is_idempotent(v5_connection):
    assert _migrate(v5_connection, BUILTIN_MIGRATIONS) == 6
    before = v5_connection.execute(
        "SELECT task_pk, plan_id, task_id FROM tasks ORDER BY task_pk;"
    ).fetchall()
    applied_before = v5_connection.execute(
        "SELECT version, name, checksum FROM schema_migrations ORDER BY version;"
    ).fetchall()

    assert _migrate(v5_connection, BUILTIN_MIGRATIONS) == 6

    assert v5_connection.execute(
        "SELECT task_pk, plan_id, task_id FROM tasks ORDER BY task_pk;"
    ).fetchall() == before
    assert v5_connection.execute(
        "SELECT version, name, checksum FROM schema_migrations ORDER BY version;"
    ).fetchall() == applied_before


def test_surrogate_ids_are_never_reused(v5_connection):
    _migrate(v5_connection, BUILTIN_MIGRATIONS)
    with foreign_keys_disabled(v5_connection):
        v5_connection.execute("BEGIN IMMEDIATE;")
        v5_connection.execute(
            "INSERT INTO tasks (plan_id, task_id, position, title) "
            "VALUES ('agentic', 'task-009', 2, 'temp');"
        )
        inserted = v5_connection.execute(
            "SELECT task_pk FROM tasks WHERE plan_id = 'agentic' AND task_id = 'task-009';"
        ).fetchone()["task_pk"]
        v5_connection.execute(
            "DELETE FROM tasks WHERE plan_id = 'agentic' AND task_pk = ?;", (inserted,)
        )
        v5_connection.commit()

    v5_connection.execute(
        "INSERT INTO tasks (plan_id, task_id, position, title) "
        "VALUES ('agentic', 'task-010', 2, 'after delete');"
    )
    later = v5_connection.execute(
        "SELECT task_pk FROM tasks WHERE plan_id = 'agentic' AND task_id = 'task-010';"
    ).fetchone()["task_pk"]
    assert later > inserted


def test_deleting_a_task_cascades_and_deleting_a_plan_cascades(v5_connection):
    _migrate(v5_connection, BUILTIN_MIGRATIONS)
    task_pk = v5_connection.execute(
        "SELECT task_pk FROM tasks WHERE plan_id = 'agentic' AND task_id = 'task-001';"
    ).fetchone()["task_pk"]
    v5_connection.execute(
        "DELETE FROM tasks WHERE plan_id = 'agentic' AND task_pk = ?;", (task_pk,)
    )
    v5_connection.commit()

    assert v5_connection.execute(
        "SELECT COUNT(*) FROM task_notes WHERE plan_id = 'agentic';"
    ).fetchone()[0] == 0
    assert v5_connection.execute(
        "SELECT COUNT(*) FROM task_dependencies WHERE plan_id = 'agentic';"
    ).fetchone()[0] == 0
    assert v5_connection.execute(
        "SELECT COUNT(*) FROM task_notes WHERE plan_id = 'vote_social';"
    ).fetchone()[0] == 1

    v5_connection.execute("DELETE FROM plans WHERE id = 'vote_social';")
    v5_connection.commit()
    assert v5_connection.execute(
        "SELECT COUNT(*) FROM tasks WHERE plan_id = 'vote_social';"
    ).fetchone()[0] == 0
    assert v5_connection.execute(
        "SELECT COUNT(*) FROM task_notes WHERE plan_id = 'vote_social';"
    ).fetchone()[0] == 0


def _v5_tasks_columns(connection: sqlite3.Connection) -> list[str]:
    return [row["name"] for row in connection.execute("PRAGMA table_info(tasks);")]


def test_v6_rolls_back_when_a_child_row_cannot_be_mapped(v5_connection):
    # A dependency naming a task that does not exist cannot be mapped.
    with foreign_keys_disabled(v5_connection):
        v5_connection.execute("BEGIN IMMEDIATE;")
        v5_connection.execute(
            "INSERT INTO task_dependencies (plan_id, task_id, depends_on_id, dep_order) "
            "VALUES ('agentic', 'task-002', 'task-ghost', 1);"
        )
        v5_connection.commit()

    before_columns = _v5_tasks_columns(v5_connection)
    with pytest.raises(SchemaMigrationError):
        _migrate(v5_connection, BUILTIN_MIGRATIONS)

    assert _v5_tasks_columns(v5_connection) == before_columns
    assert "task_pk" not in _v5_tasks_columns(v5_connection)
    versions = [
        row["version"]
        for row in v5_connection.execute(
            "SELECT version FROM schema_migrations ORDER BY version;"
        )
    ]
    assert 6 not in versions
    assert v5_connection.execute("SELECT COUNT(*) FROM tasks;").fetchone()[0] == 4


def test_v6_rolls_back_when_an_orphan_plan_names_a_missing_project(v5_connection):
    with foreign_keys_disabled(v5_connection):
        v5_connection.execute("BEGIN IMMEDIATE;")
        v5_connection.execute(
            "INSERT INTO plans (id, project) VALUES ('stray', 'ghost_project');"
        )
        v5_connection.commit()

    with pytest.raises(SchemaMigrationError) as excinfo:
        _migrate(v5_connection, BUILTIN_MIGRATIONS)
    assert "ghost_project" in str(excinfo.value)
    assert "task_pk" not in _v5_tasks_columns(v5_connection)


def test_foreign_key_check_violation_blocks_the_commit():
    """A migration that leaves a dangling row must not commit."""
    connection = connect_enforced(":memory:")
    try:
        apply_pending_migrations(connection, V5_MIGRATIONS)
        _seed_v5(connection)
        assert apply_pending_migrations(connection, BUILTIN_MIGRATIONS) == 6

        # A migration that leaves an unmapped child row behind: legal only while
        # foreign keys are off, which is exactly what PRAGMA foreign_key_check
        # is there to catch before the commit.
        dangling = SchemaMigration(
            version=7,
            name="v7_dangling_child_probe",
            sql="""
            INSERT INTO task_notes (plan_id, task_pk, author, content)
            VALUES ('agentic', 99999, 'probe', 'dangling note');
            """,
            requires_foreign_keys_off=True,
        )
        with pytest.raises(SchemaMigrationError) as excinfo:
            apply_pending_migrations(connection, BUILTIN_MIGRATIONS + [dangling])

        assert isinstance(excinfo.value, sqlite3.IntegrityError)
        assert "foreign-key violation" in str(excinfo.value)
        versions = [
            row["version"]
            for row in connection.execute(
                "SELECT version FROM schema_migrations ORDER BY version;"
            )
        ]
        assert 7 not in versions
        assert connection.execute(
            "SELECT COUNT(*) FROM task_notes WHERE task_pk = 99999;"
        ).fetchone()[0] == 0
        assert connection.execute("PRAGMA foreign_keys;").fetchone()[0] == 1
    finally:
        connection.close()
