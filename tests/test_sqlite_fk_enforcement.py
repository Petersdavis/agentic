"""Tests for enforced ``PRAGMA foreign_keys = ON`` connections.

Locks down the contract of
``docs/decisions/0008-direct-sql-foreign-key-enforcement.md``: every connection
opened through the shared helper reports ``PRAGMA foreign_keys = 1``, a missing
parent row is rejected, and no module under ``src/storage`` may open SQLite
itself.
"""

from __future__ import annotations

import ast
import sqlite3
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from storage.connection import (  # noqa: E402
    ForeignKeyEnforcementError,
    connect_enforced,
    verify_foreign_keys,
)
from storage.sqlite import connect, enable_foreign_keys  # noqa: E402

STORAGE_DIR = SRC / "storage"
#: The only module allowed to call ``sqlite3.connect`` directly.
CONNECT_OWNER = "connection.py"


def test_connect_returns_a_connection_with_foreign_keys_enabled(tmp_path):
    db_path = tmp_path / "enforced.db"
    connection = connect(db_path)
    try:
        assert connection.execute("PRAGMA foreign_keys;").fetchone()[0] == 1
    finally:
        connection.close()


def test_connect_enforced_reports_foreign_keys_enabled_for_memory():
    connection = connect_enforced(":memory:")
    try:
        assert connection.execute("PRAGMA foreign_keys;").fetchone()[0] == 1
    finally:
        connection.close()


def test_child_row_with_missing_task_reference_raises_integrity_error():
    from storage.schema import (
        V6_TASKS_TABLE_DDL,
        V6_TASK_DEPENDENCIES_TABLE_DDL,
    )

    connection = connect(":memory:")
    try:
        connection.execute("CREATE TABLE plans (id TEXT PRIMARY KEY) STRICT;")
        connection.execute(V6_TASKS_TABLE_DDL)
        connection.execute(V6_TASK_DEPENDENCIES_TABLE_DDL)
        connection.execute("INSERT INTO plans (id) VALUES ('p');")
        connection.execute(
            "INSERT INTO tasks (plan_id, task_id, position, title) "
            "VALUES ('p', 'task-001', 0, 'first');"
        )
        task_pk = connection.execute(
            "SELECT task_pk FROM tasks WHERE task_id = 'task-001';"
        ).fetchone()[0]

        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO task_dependencies (plan_id, task_pk, depends_on_pk) "
                "VALUES ('p', ?, 9999);",
                (task_pk,),
            )
    finally:
        connection.close()


def test_enable_foreign_keys_rejects_an_open_transaction():
    connection = connect(":memory:")
    try:
        connection.execute("CREATE TABLE t (id INTEGER);")
        connection.execute("BEGIN IMMEDIATE;")
        with pytest.raises(ForeignKeyEnforcementError):
            enable_foreign_keys(connection)
        assert connection.execute("PRAGMA foreign_keys;").fetchone()[0] == 1
    finally:
        connection.rollback()
        connection.close()


def test_verify_foreign_keys_raises_for_a_disabled_connection():
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("PRAGMA foreign_keys = OFF;")
        with pytest.raises(ForeignKeyEnforcementError):
            verify_foreign_keys(connection)
    finally:
        connection.close()


def _direct_connect_calls(path: Path) -> list[int]:
    """Return line numbers of every ``sqlite3.connect`` call in ``path``."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        target = node.func
        if isinstance(target, ast.Attribute) and target.attr == "connect":
            owner = target.value
            if isinstance(owner, ast.Name) and owner.id == "sqlite3":
                found.append(node.lineno)
    return found


def test_direct_sqlite_connect_is_confined_to_the_connection_module():
    offenders = {
        path.name: _direct_connect_calls(path)
        for path in sorted(STORAGE_DIR.glob("*.py"))
        if path.name != CONNECT_OWNER and _direct_connect_calls(path)
    }
    assert offenders == {}, (
        "sqlite3.connect must only be called from "
        f"src/storage/{CONNECT_OWNER}; found direct calls in {offenders}"
    )
