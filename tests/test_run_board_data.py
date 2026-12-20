"""Tests for the read-only run board data layer (``src/ui/run_board_data.py``).

The registry fixture is built with the real migration
(``storage.migrations.BUILTIN_MIGRATIONS``) so the column names exercised here
are the columns the migration actually creates. Every read-path assertion runs
against the shipped schema, and the static assertions guard ADR 0002 section 2 /
section 6 and ADR 0008: no write SQL, no model client import, and no
``sqlite3.connect`` outside ``storage.connection``.
"""

from __future__ import annotations

import ast
import datetime
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from storage.connection import connect_enforced  # noqa: E402
from storage.migrations import (  # noqa: E402
    BUILTIN_MIGRATIONS,
    apply_pending_migrations,
)
import ui  # noqa: E402
import ui.run_board_data as run_board_data  # noqa: E402
from ui.run_board_data import (  # noqa: E402
    DEFAULT_REFRESH_INTERVAL_S,
    STALE_RUNNING_AFTER_S,
    BoardRun,
    RoleCount,
    RunDetail,
    RunEventRow,
    classify_stale,
    get_role_counts,
    get_run_detail,
    list_board_runs,
    list_run_events,
)

MODULE_PATH = SRC / "ui" / "run_board_data.py"

#: Fixed reference instant so elapsed values and staleness are deterministic.
NOW = datetime.datetime(2026, 12, 20, 12, 0, 0, tzinfo=datetime.timezone.utc)


def _iso(seconds_ago: int) -> str:
    """Format an instant ``seconds_ago`` before :data:`NOW` per the 0001 format."""
    moment = NOW - datetime.timedelta(seconds=seconds_ago)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _dead_pid() -> int:
    """Return the pid of a subprocess that has already exited."""
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    return process.pid


# -- registry fixture ---------------------------------------------------


def _insert_run(connection: sqlite3.Connection, **values: object) -> None:
    columns = ", ".join(values)
    placeholders = ", ".join("?" for _ in values)
    connection.execute(
        f"INSERT INTO runs ({columns}) VALUES ({placeholders});",
        tuple(values.values()),
    )


def _insert_event(
    connection: sqlite3.Connection,
    run_id: str,
    seq: int,
    *,
    kind: str = "stage",
    payload: dict | None = None,
    ts: str | None = None,
) -> None:
    connection.execute(
        "INSERT INTO run_events (run_id, seq, ts, kind, payload_json) "
        "VALUES (?, ?, ?, ?, ?);",
        (
            run_id,
            seq,
            ts if ts is not None else _iso(1),
            kind,
            json.dumps(payload if payload is not None else {}),
        ),
    )


def _build_registry(tmp_path: Path, *, fill=None) -> Path:
    """Create a migrated registry database and return its path."""
    db_path = tmp_path / "agentic.db"
    connection = connect_enforced(db_path)
    try:
        apply_pending_migrations(connection, BUILTIN_MIGRATIONS)
        if fill is not None:
            fill(connection)
        connection.commit()
    finally:
        connection.close()
    return db_path


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> datetime.datetime:
    """Pin the data layer's single ``now`` read to :data:`NOW`."""
    monkeypatch.setattr(run_board_data, "_now_utc", lambda: NOW)
    return NOW


# -- exported constants and package surface -----------------------------


def test_exported_constants_are_seconds_floats():
    assert DEFAULT_REFRESH_INTERVAL_S == 1.0
    assert STALE_RUNNING_AFTER_S == 120.0
    assert isinstance(DEFAULT_REFRESH_INTERVAL_S, float)
    assert isinstance(STALE_RUNNING_AFTER_S, float)
    assert run_board_data._STALE_THRESHOLD_SECONDS == int(STALE_RUNNING_AFTER_S) == 120
    assert run_board_data._READ_ONLY_TIMEOUT_S == 0.1


def test_ui_package_reexports_the_data_layer_api():
    assert set(ui.__all__) >= {
        "DEFAULT_REFRESH_INTERVAL_S",
        "STALE_RUNNING_AFTER_S",
        "BoardRun",
        "RoleCount",
        "RunDetail",
        "RunEventRow",
        "classify_stale",
        "get_role_counts",
        "get_run_detail",
        "list_board_runs",
        "list_run_events",
    }
    assert ui.list_board_runs is list_board_runs
    assert ui.classify_stale is classify_stale
    for name in ui.__all__:
        assert hasattr(ui, name), f"ui.__all__ names a missing attribute: {name}"


# -- list_board_runs ----------------------------------------------------


def test_list_board_runs_returns_one_projected_row_per_run(tmp_path, clock):
    def fill(connection):
        _insert_run(
            connection,
            run_id="run_1",
            role="worker",
            pipeline="worker_agent",
            task_id="task-009",
            attempt=2,
            status="running",
            started_at=_iso(30),
            pid=os.getpid(),
        )

    db_path = _build_registry(tmp_path, fill=fill)

    runs = list_board_runs(db_path)

    assert runs == [
        BoardRun(
            run_id="run_1",
            role="worker",
            pipeline="worker_agent",
            task_id="task-009",
            status="running",
            attempt=2,
            started_at=_iso(30),
            ended_at=None,
            elapsed_seconds=30.0,
            is_stale=False,
        )
    ]


def test_list_board_runs_orders_by_started_at_then_run_id_descending(tmp_path, clock):
    def fill(connection):
        for run_id, seconds_ago in (
            ("run_oldest", 300),
            ("run_aaa", 100),
            ("run_bbb", 100),
            ("run_newest", 10),
        ):
            _insert_run(
                connection,
                run_id=run_id,
                role="worker",
                status="succeeded",
                started_at=_iso(seconds_ago),
                ended_at=_iso(seconds_ago - 5),
            )

    db_path = _build_registry(tmp_path, fill=fill)

    assert [run.run_id for run in list_board_runs(db_path)] == [
        "run_newest",
        "run_bbb",
        "run_aaa",
        "run_oldest",
    ]


def test_list_board_runs_elapsed_for_active_finished_and_broken_rows(tmp_path, clock):
    def fill(connection):
        # Active: measured against "now".
        _insert_run(
            connection,
            run_id="run_active",
            role="worker",
            status="running",
            started_at=_iso(60),
            pid=os.getpid(),
        )
        # Finished: measured from ended_at - started_at.
        _insert_run(
            connection,
            run_id="run_finished",
            role="worker",
            status="succeeded",
            started_at=_iso(400),
            ended_at=_iso(340),
        )
        # Terminal row with no ended_at is a contract violation -> unknown.
        _insert_run(
            connection,
            run_id="run_broken",
            role="worker",
            status="failed",
            started_at=_iso(400),
            ended_at=None,
        )
        # Clock skew: a start in the future clamps to zero.
        _insert_run(
            connection,
            run_id="run_skew",
            role="worker",
            status="running",
            started_at=_iso(-45),
            pid=os.getpid(),
        )

    db_path = _build_registry(tmp_path, fill=fill)
    by_id = {run.run_id: run for run in list_board_runs(db_path)}

    assert by_id["run_active"].elapsed_seconds == 60.0
    assert by_id["run_finished"].elapsed_seconds == 60.0
    assert by_id["run_broken"].elapsed_seconds is None
    assert by_id["run_skew"].elapsed_seconds == 0.0


def test_list_board_runs_flags_old_running_row_with_dead_pid(tmp_path, clock):
    dead_pid = _dead_pid()

    def fill(connection):
        _insert_run(
            connection,
            run_id="run_dead",
            role="worker",
            status="running",
            started_at=_iso(300),
            pid=dead_pid,
        )

    db_path = _build_registry(tmp_path, fill=fill)

    (run,) = list_board_runs(db_path)
    assert run.is_stale is True


def test_list_board_runs_does_not_flag_old_running_row_with_alive_pid(tmp_path, clock):
    def fill(connection):
        _insert_run(
            connection,
            run_id="run_alive",
            role="worker",
            status="running",
            started_at=_iso(10_000),
            pid=os.getpid(),
        )

    db_path = _build_registry(tmp_path, fill=fill)

    (run,) = list_board_runs(db_path)
    assert run.is_stale is False


def test_list_board_runs_flags_old_running_row_with_missing_pid(tmp_path, clock):
    def fill(connection):
        _insert_run(
            connection,
            run_id="run_no_pid",
            role="worker",
            status="running",
            started_at=_iso(300),
            pid=None,
        )

    db_path = _build_registry(tmp_path, fill=fill)

    (run,) = list_board_runs(db_path)
    assert run.is_stale is True


def test_list_board_runs_skips_pid_check_for_a_foreign_host(tmp_path, clock):
    def fill(connection):
        _insert_run(
            connection,
            run_id="run_foreign",
            role="worker",
            status="running",
            started_at=_iso(300),
            pid=os.getpid(),
            host="some-other-host.invalid",
        )

    db_path = _build_registry(tmp_path, fill=fill)

    (run,) = list_board_runs(db_path)
    assert run.is_stale is True


def test_list_board_runs_never_flags_terminal_rows(tmp_path, clock):
    dead_pid = _dead_pid()

    def fill(connection):
        for run_id, status in (
            ("run_succeeded", "succeeded"),
            ("run_failed", "failed"),
            ("run_cancelled", "cancelled"),
        ):
            _insert_run(
                connection,
                run_id=run_id,
                role="worker",
                status=status,
                started_at=_iso(10_000),
                ended_at=_iso(9_900),
                pid=dead_pid,
            )

    db_path = _build_registry(tmp_path, fill=fill)

    assert [run.is_stale for run in list_board_runs(db_path)] == [False, False, False]


# -- classify_stale -----------------------------------------------------


def test_classify_stale_returns_false_for_non_running_status():
    dead_pid = _dead_pid()
    for status in ("succeeded", "failed", "cancelled", "", "RUNNING"):
        assert (
            classify_stale(status, _iso(10_000), None, dead_pid, now=NOW) is False
        )


def test_classify_stale_threshold_boundary_is_not_stale():
    dead_pid = _dead_pid()
    # Exactly at the threshold: old only when strictly older.
    assert (
        classify_stale("running", _iso(120), None, dead_pid, now=NOW) is False
    )
    assert classify_stale("running", _iso(121), None, dead_pid, now=NOW) is True


def test_classify_stale_requires_an_old_timestamp():
    dead_pid = _dead_pid()
    assert classify_stale("running", _iso(5), None, dead_pid, now=NOW) is False


def test_classify_stale_treats_a_live_pid_as_not_stale():
    assert classify_stale("running", _iso(10_000), None, os.getpid(), now=NOW) is False


def test_classify_stale_timestamp_only_when_pid_is_missing():
    assert classify_stale("running", _iso(10_000), None, None, now=NOW) is True
    assert classify_stale("running", _iso(10_000), None, None, now=NOW, host=None) is True


def test_classify_stale_timestamp_only_for_a_foreign_host():
    assert (
        classify_stale(
            "running",
            _iso(10_000),
            None,
            os.getpid(),
            now=NOW,
            host="some-other-host.invalid",
        )
        is True
    )


def test_classify_stale_keeps_the_pid_check_for_the_local_host():
    assert (
        classify_stale(
            "running",
            _iso(10_000),
            None,
            os.getpid(),
            now=NOW,
            host=socket.gethostname(),
        )
        is False
    )


def test_classify_stale_prefers_last_activity_at_over_started_at():
    dead_pid = _dead_pid()
    assert (
        classify_stale("running", _iso(10_000), _iso(5), dead_pid, now=NOW) is False
    )
    assert (
        classify_stale("running", _iso(5), _iso(1_000), dead_pid, now=NOW) is True
    )


def test_classify_stale_is_false_for_missing_or_unparseable_basis():
    dead_pid = _dead_pid()
    assert classify_stale("running", None, None, dead_pid, now=NOW) is False
    assert classify_stale("running", "not-a-timestamp", None, dead_pid, now=NOW) is False
    assert (
        classify_stale("running", _iso(10_000), "not-a-timestamp", dead_pid, now=NOW)
        is False
    )


def test_classify_stale_treats_permission_error_as_alive(monkeypatch):
    class _PermissionDeniedOs:
        @staticmethod
        def kill(pid: int, sig: int) -> None:
            raise PermissionError("EPERM")

    monkeypatch.setattr(run_board_data, "os", _PermissionDeniedOs)

    assert classify_stale("running", _iso(10_000), None, 4242, now=NOW) is False


def test_classify_stale_falls_back_to_timestamp_on_an_undetermined_probe(monkeypatch):
    class _BrokenOs:
        @staticmethod
        def kill(pid: int, sig: int) -> None:
            raise OSError("kernel said no")

    monkeypatch.setattr(run_board_data, "os", _BrokenOs)

    assert classify_stale("running", _iso(10_000), None, 4242, now=NOW) is True
    assert classify_stale("running", _iso(5), None, 4242, now=NOW) is False


def test_classify_stale_uses_the_current_clock_when_now_is_omitted():
    dead_pid = _dead_pid()
    long_ago = _iso(10_000).replace("2026-12-20", "2020-01-01")
    fresh = datetime.datetime.now(datetime.timezone.utc)
    fresh_text = fresh.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

    assert classify_stale("running", long_ago, None, dead_pid) is True
    assert classify_stale("running", fresh_text, None, dead_pid) is False


# -- get_run_detail and list_run_events ---------------------------------


def test_get_run_detail_projects_text_fields_and_ordered_events(tmp_path, clock):
    def fill(connection):
        _insert_run(
            connection,
            run_id="run_detail",
            role="worker",
            pipeline="worker_agent",
            task_id="task-009",
            attempt=1,
            status="failed",
            started_at=_iso(600),
            ended_at=_iso(540),
            pid=os.getpid(),
            prompt="do the thing",
            output="partial output",
            error="boom",
        )
        # Deliberately inserted out of order.
        _insert_event(
            connection, "run_detail", 3, kind="error", payload={"message": "boom"}
        )
        _insert_event(
            connection,
            "run_detail",
            1,
            kind="prompt",
            payload={"preview": "do the thing"},
        )
        _insert_event(connection, "run_detail", 2, kind="stage", payload={"stage": "running"})
        # Another run's events must not leak into this run's detail.
        _insert_run(
            connection,
            run_id="run_other",
            role="worker",
            status="running",
            started_at=_iso(1_000),
            pid=os.getpid(),
        )
        _insert_event(connection, "run_other", 1, kind="stage", payload={"stage": "other"})

    db_path = _build_registry(tmp_path, fill=fill)

    detail = get_run_detail("run_detail", db_path)

    assert detail is not None
    assert isinstance(detail, RunDetail)
    assert detail.prompt == "do the thing"
    assert detail.output == "partial output"
    assert detail.error == "boom"
    assert detail.run.run_id == "run_detail"
    assert detail.run.task_id == "task-009"
    assert detail.run.elapsed_seconds == 60.0
    assert [event.seq for event in detail.events] == [1, 2, 3]
    assert [event.kind for event in detail.events] == ["prompt", "stage", "error"]
    assert detail.events[0] == RunEventRow(
        seq=1,
        kind="prompt",
        payload={"preview": "do the thing"},
        ts=_iso(1),
    )
    assert all(event.payload for event in detail.events)


def test_get_run_detail_returns_none_for_an_unknown_run(tmp_path, clock):
    db_path = _build_registry(tmp_path)

    assert get_run_detail("run_missing", db_path) is None


def test_list_run_events_orders_by_seq_ascending_and_ignores_other_runs(tmp_path, clock):
    def fill(connection):
        _insert_run(
            connection,
            run_id="run_a",
            role="worker",
            status="running",
            started_at=_iso(30),
            pid=os.getpid(),
        )
        _insert_run(
            connection,
            run_id="run_b",
            role="worker",
            status="running",
            started_at=_iso(20),
            pid=os.getpid(),
        )
        _insert_event(connection, "run_a", 10, kind="output", payload={"preview": "c"})
        _insert_event(connection, "run_a", 2, kind="tool_call", payload={"command": "ls"})
        _insert_event(connection, "run_a", 7, kind="stage", payload={"stage": "s"})
        _insert_event(connection, "run_b", 1, kind="stage", payload={"stage": "other"})

    db_path = _build_registry(tmp_path, fill=fill)

    events = list_run_events("run_a", db_path)

    assert [event.seq for event in events] == [2, 7, 10]
    assert [event.kind for event in events] == ["tool_call", "stage", "output"]
    assert events[0].payload == {"command": "ls"}
    assert events[0].ts == _iso(1)


def test_list_run_events_returns_empty_for_an_unknown_run(tmp_path, clock):
    db_path = _build_registry(tmp_path)

    assert list_run_events("run_missing", db_path) == []


def test_list_run_events_tolerates_a_damaged_payload(tmp_path, clock):
    def fill(connection):
        _insert_run(
            connection,
            run_id="run_torn",
            role="worker",
            status="running",
            started_at=_iso(30),
            pid=os.getpid(),
        )
        connection.execute(
            "INSERT INTO run_events (run_id, seq, ts, kind, payload_json) "
            "VALUES (?, ?, ?, ?, ?);",
            ("run_torn", 1, _iso(2), "output", '{"preview": "trunc'),
        )

    db_path = _build_registry(tmp_path, fill=fill)

    (event,) = list_run_events("run_torn", db_path)
    assert event.seq == 1
    assert event.payload == {}


# -- get_role_counts ----------------------------------------------------


def test_get_role_counts_buckets_active_inactive_and_instances(tmp_path, clock):
    dead_pid = _dead_pid()

    def fill(connection):
        # worker: one live fresh running row.
        _insert_run(
            connection,
            run_id="run_w_active",
            role="worker",
            status="running",
            started_at=_iso(10),
            pid=os.getpid(),
        )
        # worker: stale running row -> inactive.
        _insert_run(
            connection,
            run_id="run_w_stale",
            role="worker",
            status="running",
            started_at=_iso(10_000),
            pid=dead_pid,
        )
        # worker: terminal row -> inactive.
        _insert_run(
            connection,
            run_id="run_w_done",
            role="worker",
            status="succeeded",
            started_at=_iso(500),
            ended_at=_iso(400),
        )
        # orchestrator: one live fresh running row.
        _insert_run(
            connection,
            run_id="run_o_active",
            role="orchestrator",
            status="running",
            started_at=_iso(5),
            pid=os.getpid(),
        )

    db_path = _build_registry(tmp_path, fill=fill)

    counts = get_role_counts(db_path)

    assert counts == [
        RoleCount(role="orchestrator", active=1, inactive=0, instances=1),
        RoleCount(role="worker", active=1, inactive=2, instances=3),
    ]
    assert all(isinstance(count, RoleCount) for count in counts)


def test_get_role_counts_treats_running_rows_without_a_pid_as_stale(tmp_path, clock):
    def fill(connection):
        _insert_run(
            connection,
            run_id="run_no_pid",
            role="worker",
            status="running",
            started_at=_iso(1_000),
            pid=None,
        )

    db_path = _build_registry(tmp_path, fill=fill)

    assert get_role_counts(db_path) == [
        RoleCount(role="worker", active=0, inactive=1, instances=1)
    ]


def test_get_role_counts_returns_empty_for_an_empty_registry(tmp_path, clock):
    db_path = _build_registry(tmp_path)

    assert get_role_counts(db_path) == []


def test_get_role_counts_keeps_a_null_role_as_its_own_bucket(tmp_path, clock):
    """A NULL role sorts last and is its own bucket.

    ``runs.role`` is ``NOT NULL`` in the shipped schema, so this exercises the
    read path against a hand-built table (a partially written or legacy file)
    that omits the constraint: the read path must degrade, not raise.
    """
    db_path = tmp_path / "loose.db"
    connection = connect_enforced(db_path)
    try:
        connection.execute(
            "CREATE TABLE runs (run_id TEXT PRIMARY KEY, role TEXT, pipeline TEXT, "
            "task_id TEXT, attempt INTEGER, status TEXT, started_at TEXT, "
            "ended_at TEXT, pid INTEGER, host TEXT);"
        )
        _insert_run(
            connection,
            run_id="run_null_role",
            role=None,
            status="succeeded",
            started_at=_iso(100),
            ended_at=_iso(90),
        )
        _insert_run(
            connection,
            run_id="run_worker",
            role="worker",
            status="succeeded",
            started_at=_iso(100),
            ended_at=_iso(90),
        )
        connection.commit()
    finally:
        connection.close()

    assert get_role_counts(db_path) == [
        RoleCount(role="worker", active=0, inactive=1, instances=1),
        RoleCount(role=None, active=0, inactive=1, instances=1),
    ]


# -- missing database, memory database, busy database -------------------


def test_missing_database_returns_empty_results_without_creating_a_file(tmp_path):
    db_path = tmp_path / "absent" / "agentic.db"

    assert list_board_runs(db_path) == []
    assert get_run_detail("run_missing", db_path) is None
    assert list_run_events("run_missing", db_path) == []
    assert get_role_counts(db_path) == []

    assert not db_path.exists()
    assert not db_path.parent.exists()


def test_missing_database_path_can_be_a_plain_string(tmp_path):
    assert list_board_runs(str(tmp_path / "nowhere.db")) == []


def test_memory_database_returns_empty_results(tmp_path):
    assert list_board_runs(":memory:") == []
    assert get_run_detail("run_missing", ":memory:") is None
    assert list_run_events("run_missing", ":memory:") == []
    assert get_role_counts(":memory:") == []


def test_database_without_registry_tables_returns_empty_results(tmp_path):
    db_path = tmp_path / "empty.db"
    connect_enforced(db_path).close()

    assert list_board_runs(db_path) == []
    assert get_run_detail("run_missing", db_path) is None
    assert list_run_events("run_missing", db_path) == []
    assert get_role_counts(db_path) == []


def test_locked_database_degrades_to_empty_results(tmp_path, monkeypatch, clock):
    db_path = _build_registry(tmp_path)

    def _busy_connect(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(run_board_data, "connect_enforced", _busy_connect)

    assert list_board_runs(db_path) == []
    assert get_run_detail("run_missing", db_path) is None
    assert list_run_events("run_missing", db_path) == []
    assert get_role_counts(db_path) == []


def test_busy_query_degrades_while_the_connection_succeeds(tmp_path, monkeypatch, clock):
    def fill(connection):
        _insert_run(
            connection,
            run_id="run_1",
            role="worker",
            status="running",
            started_at=_iso(30),
            pid=os.getpid(),
        )

    db_path = _build_registry(tmp_path, fill=fill)

    class _BusyConnection:
        row_factory = None

        def execute(self, *args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        def close(self) -> None:
            pass

    monkeypatch.setattr(
        run_board_data, "_open_read_only", lambda path: _BusyConnection()
    )

    assert list_board_runs(db_path) == []
    assert get_run_detail("run_1", db_path) is None
    assert list_run_events("run_1", db_path) == []
    assert get_role_counts(db_path) == []


def test_concurrent_writer_does_not_raise_out_of_the_data_layer(tmp_path, clock):
    def fill(connection):
        _insert_run(
            connection,
            run_id="run_1",
            role="worker",
            status="succeeded",
            started_at=_iso(300),
            ended_at=_iso(200),
        )

    db_path = _build_registry(tmp_path, fill=fill)
    writer = connect_enforced(db_path)
    try:
        writer.execute("BEGIN IMMEDIATE;")
        writer.execute(
            "INSERT INTO runs (run_id, role, status, started_at) "
            "VALUES ('run_writer', 'worker', 'running', ?);",
            (_iso(5),),
        )
        # The writer holds its transaction open; the read path must not raise.
        assert isinstance(list_board_runs(db_path), list)
        assert isinstance(get_role_counts(db_path), list)
        detail = get_run_detail("run_1", db_path)
        assert detail is None or isinstance(detail, RunDetail)
        assert list_run_events("run_1", db_path) == []
    finally:
        writer.rollback()
        writer.close()

    # The rolled-back writer row is gone; the original row is untouched.
    assert [run.run_id for run in list_board_runs(db_path)] == ["run_1"]


# -- the read path never writes ----------------------------------------


def test_reads_leave_the_registry_file_and_directory_untouched(tmp_path, clock):
    def fill(connection):
        _insert_run(
            connection,
            run_id="run_1",
            role="worker",
            status="running",
            started_at=_iso(30),
            pid=os.getpid(),
            prompt="p",
            output="o",
            error=None,
        )
        _insert_event(connection, "run_1", 1, kind="prompt", payload={"preview": "p"})

    db_path = _build_registry(tmp_path, fill=fill)
    before_listing = sorted(os.listdir(tmp_path))
    before_bytes = db_path.read_bytes()
    before_mtime = db_path.stat().st_mtime_ns

    assert len(list_board_runs(db_path)) == 1
    assert get_run_detail("run_1", db_path) is not None
    assert len(list_run_events("run_1", db_path)) == 1
    assert get_role_counts(db_path) == [
        RoleCount(role="worker", active=1, inactive=0, instances=1)
    ]

    assert sorted(os.listdir(tmp_path)) == before_listing
    assert db_path.read_bytes() == before_bytes
    assert db_path.stat().st_mtime_ns == before_mtime
    assert not (tmp_path / "agentic.db-wal").exists()
    assert not (tmp_path / "agentic.db-journal").exists()


def test_reads_never_recreate_a_deleted_database(tmp_path, clock):
    db_path = _build_registry(tmp_path)
    db_path.unlink()

    assert list_board_runs(db_path) == []
    assert get_role_counts(db_path) == []
    assert not db_path.exists()


# -- static source assertions (requirement 12) -------------------------


def _module_source() -> str:
    assert MODULE_PATH.is_file(), f"missing data layer: {MODULE_PATH}"
    return MODULE_PATH.read_text(encoding="utf-8")


def _imported_names(source: str) -> set[str]:
    """Return every imported module and imported symbol name."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            names.add(module)
            names.update(f"{module}.{alias.name}" for alias in node.names)
    return names


#: Case-sensitive: the module text must not spell any write keyword, even in
#: prose, so a stray statement cannot hide behind documentation.
_WRITE_KEYWORD_RE = re.compile(
    r"\b(?:INSERT|UPDATE|DELETE|CREATE|DROP|ALTER|REPLACE)\b"
)

#: Model-client dependencies the board must never import.
_MODEL_CLIENT_TOKENS = (
    "litellm",
    "openai",
    "anthropic",
    "langchain",
    "langgraph",
    "model_factory",
    "embedding_client",
)


def test_module_contains_no_write_sql_keywords():
    source = _module_source()
    assert _WRITE_KEYWORD_RE.findall(source) == []


def test_module_contains_no_model_client_imports():
    source = _module_source()
    lowered = source.lower()
    for token in _MODEL_CLIENT_TOKENS:
        assert token not in lowered, f"module mentions a model client: {token}"
    assert re.search(
        r"^\s*(?:import|from)\s+[\w.]*\bllm\b", source, re.MULTILINE
    ) is None
    imported = _imported_names(source)
    assert not {name for name in imported if "llm" in name.lower()}


def test_module_imports_no_writable_store_and_no_run_store():
    imported = _imported_names(_module_source())
    assert not {name for name in imported if name.startswith("storage.sqlite")}
    assert not {name for name in imported if name.startswith("storage.run_store")}
    assert not {name for name in imported if "SqliteStore" in name}
    assert "storage.connection.connect_enforced" in imported


def test_module_never_calls_sqlite3_connect_directly():
    source = _module_source()
    # ADR 0008: ``storage.connection`` is the only module allowed to open one.
    assert "sqlite3.connect" not in source
    assert re.search(r"sqlite3\s*\.\s*connect", source) is None
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            target = node.func
            name = getattr(target, "attr", None) or getattr(target, "id", None)
            assert name != "connect", "the data layer must not open its own connection"


def _code_strings(source: str) -> list[str]:
    """Return the module's string constants, excluding docstrings."""
    tree = ast.parse(source)
    docstrings: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            doc = ast.get_docstring(node, clean=False)
            if doc is not None:
                docstrings.add(doc)
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value not in docstrings
    ]


def test_module_opens_read_only_through_the_enforced_helper():
    source = _module_source()
    assert "connect_enforced" in source
    assert "read_only=True" in source
    assert "timeout=_READ_ONLY_TIMEOUT_S" in source
    assert re.search(r"_READ_ONLY_TIMEOUT_S\s*=\s*0\.1\b", source) is not None
    # No pragma is issued here; the read-only pragmas live in the helper.
    statements = _code_strings(source)
    assert not [value for value in statements if "pragma" in value.lower()]
    assert not [value for value in statements if "journal_mode" in value.lower()]
    assert not [value for value in statements if "synchronous" in value.lower()]


def test_module_never_migrates_and_never_creates_directories():
    source = _module_source()
    assert "apply_pending_migrations" not in source
    assert "mkdir" not in source


def test_board_run_timestamps_use_the_0001_millisecond_utc_format(tmp_path, clock):
    def fill(connection):
        _insert_run(
            connection,
            run_id="run_1",
            role="worker",
            status="running",
            started_at=_iso(1),
            pid=os.getpid(),
        )

    db_path = _build_registry(tmp_path, fill=fill)
    (run,) = list_board_runs(db_path)
    assert run.started_at is not None
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z", run.started_at)
    assert run.elapsed_seconds == 1.0
