"""Tests for the runs and run_events migration (schema version 5)."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from storage.migrations import (  # noqa: E402
    BUILTIN_MIGRATIONS,
    apply_pending_migrations,
)
from storage.connection import connect_enforced  # noqa: E402
from storage.schema import (  # noqa: E402
    EXPECTED_TABLES,
    MIGRATION_005_RUNS_AND_RUN_EVENTS_SQL,
    MIGRATION_SQL_BY_VERSION,
    V6_MIGRATION_SQL,
)
from storage.sqlite import SqliteStore  # noqa: E402

RUN_ID = "run_" + "a" * 32
CHILD_RUN_ID = "run_" + "b" * 32
STARTED_AT = "2026-12-19T14:03:22.417Z"

RUNS_COLUMNS = (
    ("run_id", "TEXT"),
    ("parent_run_id", "TEXT"),
    ("role", "TEXT"),
    ("pipeline", "TEXT"),
    ("task_id", "TEXT"),
    ("attempt", "INTEGER"),
    ("status", "TEXT"),
    ("started_at", "TEXT"),
    ("ended_at", "TEXT"),
    ("pid", "INTEGER"),
    ("host", "TEXT"),
    ("project", "TEXT"),
    ("conversation_id", "TEXT"),
    ("workspace", "TEXT"),
    ("branch", "TEXT"),
    ("model", "TEXT"),
    ("prompt", "TEXT"),
    ("output", "TEXT"),
    ("error", "TEXT"),
    ("tokens", "INTEGER"),
    ("metadata", "TEXT"),
)

RUN_EVENTS_COLUMNS = (
    ("run_id", "TEXT"),
    ("seq", "INTEGER"),
    ("ts", "TEXT"),
    ("kind", "TEXT"),
    ("payload_json", "TEXT"),
)


def _connection_at_version(version: int) -> sqlite3.Connection:
    connection = connect_enforced(":memory:")
    apply_pending_migrations(
        connection,
        [m for m in BUILTIN_MIGRATIONS if m.version <= version],
    )
    return connection


def _insert_run(
    connection: sqlite3.Connection,
    run_id: str = RUN_ID,
    *,
    parent_run_id: str | None = None,
    role: str = "worker",
    status: str = "running",
) -> None:
    connection.execute(
        "INSERT INTO runs "
        "(run_id, parent_run_id, role, status, started_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (run_id, parent_run_id, role, status, STARTED_AT),
    )


def _insert_event(
    connection: sqlite3.Connection,
    run_id: str,
    seq: int,
    kind: str = "stage",
    payload_json: str = '{"stage":"start","status":"ok","detail":null}',
) -> None:
    connection.execute(
        "INSERT INTO run_events (run_id, seq, ts, kind, payload_json) "
        "VALUES (?, ?, ?, ?, ?)",
        (run_id, seq, STARTED_AT, kind, payload_json),
    )


def test_migration_registry_is_contiguous_through_version_six() -> None:
    # v6 (task identity) was added after the runs migration; the registry must
    # stay contiguous and keep every pinned name/SQL pair stable.
    assert sorted(MIGRATION_SQL_BY_VERSION) == [1, 2, 3, 4, 5, 6]
    assert MIGRATION_SQL_BY_VERSION[5] is MIGRATION_005_RUNS_AND_RUN_EVENTS_SQL
    assert MIGRATION_SQL_BY_VERSION[6] is V6_MIGRATION_SQL
    assert sorted(m.version for m in BUILTIN_MIGRATIONS) == [1, 2, 3, 4, 5, 6]

    by_version = {m.version: m for m in BUILTIN_MIGRATIONS}
    assert by_version[5].name == "005_runs_and_run_events"
    assert by_version[5].sql is MIGRATION_005_RUNS_AND_RUN_EVENTS_SQL
    assert by_version[6].name == "v6_task_identity"
    assert by_version[6].sql is V6_MIGRATION_SQL
    assert by_version[6].requires_foreign_keys_off is True


def test_existing_migrations_one_to_four_are_pinned() -> None:
    # Editing or renaming any applied migration breaks existing databases with
    # a checksum mismatch, so v1-4 are pinned here byte-for-byte.
    pinned = {
        1: (
            "001_core_memory_schema",
            "7e64650c12b4c6112221fd66ee0cf62a1f2f25d0b0be4ef303b1b34111be2cd1",
        ),
        2: (
            "002_unified_plan_task_schema",
            "fede44b092ee6625f21d24af3227c7ecdca1e6865c4abaae97413c22d4d1cd51",
        ),
        3: (
            "003_project_registry_schema",
            "0a64db4327e84b0585d8dbcfc6b3c97da1a0988292d2d8383b2f4455b5715b52",
        ),
        4: (
            "004_embedding_quantization_float32",
            "8ca3d0b08671711e49610396c90c03894187150889e589d2159240d46001493a",
        ),
    }
    by_version = {m.version: m for m in BUILTIN_MIGRATIONS}
    for version, (name, checksum) in pinned.items():
        assert by_version[version].name == name
        assert by_version[version].checksum == checksum
        assert MIGRATION_SQL_BY_VERSION[version] is by_version[version].sql


def test_expected_tables_include_runs_and_run_events() -> None:
    assert "runs" in EXPECTED_TABLES
    assert "run_events" in EXPECTED_TABLES


def test_fresh_db_creates_runs_table_with_contract_columns() -> None:
    connection = _connection_at_version(5)

    columns = [
        (row["name"], row["type"])
        for row in connection.execute("PRAGMA table_info(runs)")
    ]
    assert tuple(columns) == RUNS_COLUMNS

    primary_key = [
        row["name"]
        for row in connection.execute("PRAGMA table_info(runs)")
        if row["pk"]
    ]
    assert primary_key == ["run_id"]

    notnull = {
        row["name"]: bool(row["notnull"])
        for row in connection.execute("PRAGMA table_info(runs)")
    }
    assert notnull["run_id"] is True
    assert notnull["role"] is True
    assert notnull["status"] is True
    assert notnull["started_at"] is True
    for nullable in (
        "parent_run_id",
        "pipeline",
        "task_id",
        "attempt",
        "ended_at",
        "pid",
        "host",
        "project",
        "conversation_id",
        "workspace",
        "branch",
        "model",
        "prompt",
        "output",
        "error",
        "tokens",
        "metadata",
    ):
        assert notnull[nullable] is False


def test_fresh_db_creates_run_events_table_with_composite_primary_key() -> None:
    connection = _connection_at_version(5)

    columns = [
        (row["name"], row["type"])
        for row in connection.execute("PRAGMA table_info(run_events)")
    ]
    assert tuple(columns) == RUN_EVENTS_COLUMNS

    pk_columns = [
        (row["pk"], row["name"], bool(row["notnull"]))
        for row in connection.execute("PRAGMA table_info(run_events)")
        if row["pk"]
    ]
    pk_columns.sort()
    assert pk_columns == [
        (1, "run_id", True),
        (2, "seq", True),
    ]


def test_ddl_uses_if_not_exists_strict_and_no_redundant_index() -> None:
    connection = _connection_at_version(5)

    runs_ddl = connection.execute(
        "SELECT sql FROM sqlite_master WHERE name='runs'"
    ).fetchone()[0]
    events_ddl = connection.execute(
        "SELECT sql FROM sqlite_master WHERE name='run_events'"
    ).fetchone()[0]

    assert "CREATE TABLE IF NOT EXISTS runs" in MIGRATION_005_RUNS_AND_RUN_EVENTS_SQL
    assert (
        "CREATE TABLE IF NOT EXISTS run_events"
        in MIGRATION_005_RUNS_AND_RUN_EVENTS_SQL
    )
    assert runs_ddl.rstrip().endswith("STRICT")
    assert events_ddl.rstrip().endswith("STRICT")
    assert "PRIMARY KEY (run_id, seq)" in events_ddl
    assert "UNIQUE" not in events_ddl
    assert "id INTEGER" not in events_ddl

    indexes = {
        row["name"]
        for row in connection.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='index' AND tbl_name='run_events' "
            "AND name NOT LIKE 'sqlite_autoindex_%'"
        )
    }
    assert indexes == set()
    assert "CREATE INDEX" not in MIGRATION_005_RUNS_AND_RUN_EVENTS_SQL


def test_ddl_pins_constraints_from_the_contract() -> None:
    connection = _connection_at_version(5)

    runs_ddl = connection.execute(
        "SELECT sql FROM sqlite_master WHERE name='runs'"
    ).fetchone()[0]
    events_ddl = connection.execute(
        "SELECT sql FROM sqlite_master WHERE name='run_events'"
    ).fetchone()[0]

    # Only runs.status is constrained; role/pipeline/kind stay unconstrained.
    assert runs_ddl.count("CHECK") == 1
    assert "CHECK (status IN (" in runs_ddl
    for value in ("running", "succeeded", "failed", "cancelled"):
        assert f"'{value}'" in runs_ddl
    assert "CHECK" not in events_ddl

    # parent_run_id deliberately has no foreign key; events cascade instead.
    assert "REFERENCES" not in runs_ddl
    assert "REFERENCES runs(run_id) ON DELETE CASCADE" in events_ddl

    # Timestamps are generated in Python, never by a SQLite default.
    assert "strftime" not in runs_ddl
    assert "DEFAULT" not in runs_ddl
    assert "strftime" not in events_ddl
    assert "DEFAULT" not in events_ddl


def test_status_check_rejects_off_list_values() -> None:
    connection = _connection_at_version(5)

    with pytest.raises(sqlite3.IntegrityError):
        _insert_run(connection, status="bogus")

    for status in ("running", "succeeded", "failed", "cancelled"):
        _insert_run(connection, run_id=f"run_{status:0<32}", status=status)
    count = connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
    assert count == 4


def test_role_pipeline_and_event_kind_have_no_check_constraint() -> None:
    connection = _connection_at_version(5)

    _insert_run(connection, role="a_future_role")
    connection.execute(
        "INSERT INTO runs (run_id, role, pipeline, status, started_at) "
        "VALUES (?, ?, ?, ?, ?)",
        ("run_" + "c" * 32, "orchestrator", "a_future_pipeline", "running", STARTED_AT),
    )
    _insert_event(connection, RUN_ID, 1, kind="a_future_kind")

    kinds = [row["kind"] for row in connection.execute("SELECT kind FROM run_events")]
    assert kinds == ["a_future_kind"]


def test_upgrade_from_v4_preserves_sentinel_data() -> None:
    connection = _connection_at_version(4)
    connection.execute(
        "INSERT INTO memories (id, project, content) VALUES ('m1', 'p', 'sentinel')"
    )
    connection.execute(
        "INSERT INTO projects (id, name, path) VALUES ('proj1', 'p', '/tmp/p')"
    )
    connection.commit()

    version = apply_pending_migrations(connection, BUILTIN_MIGRATIONS)
    assert version == max(m.version for m in BUILTIN_MIGRATIONS)

    memory = connection.execute(
        "SELECT project, content FROM memories WHERE id='m1'"
    ).fetchone()
    assert (memory["project"], memory["content"]) == ("p", "sentinel")
    project = connection.execute(
        "SELECT name, path FROM projects WHERE id='proj1'"
    ).fetchone()
    assert (project["name"], project["path"]) == ("p", "/tmp/p")

    tables = {
        row["name"]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    assert {"runs", "run_events"} <= tables


def test_repeated_migration_runs_are_idempotent() -> None:
    connection = _connection_at_version(4)
    apply_pending_migrations(connection, BUILTIN_MIGRATIONS)
    _insert_run(connection)
    _insert_event(connection, RUN_ID, 1)
    connection.commit()

    apply_pending_migrations(connection, BUILTIN_MIGRATIONS)
    apply_pending_migrations(connection, BUILTIN_MIGRATIONS)

    rows_for_v5 = connection.execute(
        "SELECT COUNT(*) FROM schema_migrations WHERE version=5"
    ).fetchone()[0]
    assert rows_for_v5 == 1
    total = connection.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0]
    assert total == len(BUILTIN_MIGRATIONS)

    assert connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1
    assert connection.execute("SELECT COUNT(*) FROM run_events").fetchone()[0] == 1


def test_runs_persists_all_extra_columns() -> None:
    connection = _connection_at_version(5)
    connection.execute(
        "INSERT INTO runs ("
        "run_id, parent_run_id, role, pipeline, task_id, attempt, status, "
        "started_at, ended_at, pid, host, project, conversation_id, workspace, "
        "branch, model, prompt, output, error, tokens, metadata"
        ") VALUES ("
        "?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?"
        ")",
        (
            RUN_ID,
            CHILD_RUN_ID,
            "worker",
            "orchestrator",
            "task-003",
            1,
            "succeeded",
            STARTED_AT,
            "2026-12-19T14:04:22.417Z",
            4321,
            "host-1",
            "agentic",
            "conv-1",
            "/tmp/ws",
            "task/task-003",
            "model-x",
            "do the thing",
            "done",
            "boom",
            1234,
            '{"k":"v"}',
        ),
    )
    row = connection.execute("SELECT * FROM runs WHERE run_id = ?", (RUN_ID,)).fetchone()
    assert row["attempt"] == 1
    assert row["pid"] == 4321
    assert row["host"] == "host-1"
    assert row["project"] == "agentic"
    assert row["conversation_id"] == "conv-1"
    assert row["workspace"] == "/tmp/ws"
    assert row["branch"] == "task/task-003"
    assert row["model"] == "model-x"
    assert row["prompt"] == "do the thing"
    assert row["output"] == "done"
    assert row["error"] == "boom"
    assert row["tokens"] == 1234
    assert row["metadata"] == '{"k":"v"}'
    assert row["ended_at"] == "2026-12-19T14:04:22.417Z"


def test_run_events_seq_is_unique_per_run_and_ordered() -> None:
    connection = _connection_at_version(5)
    _insert_run(connection)
    _insert_run(connection, CHILD_RUN_ID)

    _insert_event(connection, RUN_ID, 2)
    _insert_event(connection, RUN_ID, 1)
    _insert_event(connection, CHILD_RUN_ID, 1)

    with pytest.raises(sqlite3.IntegrityError):
        _insert_event(connection, RUN_ID, 1)

    seqs = [
        row["seq"]
        for row in connection.execute(
            "SELECT seq FROM run_events WHERE run_id = ? ORDER BY seq ASC",
            (RUN_ID,),
        )
    ]
    assert seqs == [1, 2]
    assert connection.execute("SELECT COUNT(*) FROM run_events").fetchone()[0] == 3


def test_deleting_run_cascades_events_but_not_children() -> None:
    connection = _connection_at_version(5)
    _insert_run(connection)
    _insert_run(connection, CHILD_RUN_ID, parent_run_id=RUN_ID)
    _insert_event(connection, RUN_ID, 1)
    _insert_event(connection, RUN_ID, 2)
    _insert_event(connection, CHILD_RUN_ID, 1)
    connection.commit()

    connection.execute("DELETE FROM runs WHERE run_id = ?", (RUN_ID,))
    connection.commit()

    remaining = [
        (row["run_id"], row["seq"])
        for row in connection.execute("SELECT run_id, seq FROM run_events")
    ]
    assert remaining == [(CHILD_RUN_ID, 1)]

    # parent_run_id has no foreign key, so the child run survives as a root.
    child = connection.execute(
        "SELECT run_id, parent_run_id FROM runs WHERE run_id = ?", (CHILD_RUN_ID,)
    ).fetchone()
    assert child["run_id"] == CHILD_RUN_ID
    assert child["parent_run_id"] == RUN_ID


def test_sqlite_store_bootstraps_to_new_schema_version() -> None:
    store = SqliteStore(":memory:")
    try:
        assert store.schema_version() == max(m.version for m in BUILTIN_MIGRATIONS)
        assert {"runs", "run_events"} <= set(store.list_tables())
    finally:
        store.close()
