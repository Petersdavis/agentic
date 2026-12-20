"""Tests for the RunStore repository over ``runs`` and ``run_events``."""

from __future__ import annotations

import datetime
import json
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from storage.run_store import (  # noqa: E402
    EVENT_KINDS,
    ROLE_VALUES,
    RUN_STATUS_CANCELLED,
    RUN_STATUS_FAILED,
    RUN_STATUS_RUNNING,
    RUN_STATUS_SUCCEEDED,
    RunRecord,
    RunStore,
    prepare_event_payload,
    truncate_text,
)
from storage.sqlite import SqliteStore  # noqa: E402

#: Fixed reference instant so staleness assertions are deterministic.
NOW = datetime.datetime(2026, 12, 20, 12, 0, 0, tzinfo=datetime.timezone.utc)


def _make_store(tmp_path: Path) -> SqliteStore:
    return SqliteStore(tmp_path / "orchestrator.db")


def _iso(seconds_ago: int) -> str:
    moment = NOW - datetime.timedelta(seconds=seconds_ago)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _insert_run(
    store: SqliteStore,
    run_id: str,
    *,
    role: str = "worker",
    status: str = RUN_STATUS_RUNNING,
    started_at: str,
    pid: int | None = None,
    host: str | None = None,
) -> None:
    """Insert a ``runs`` row directly, for rows a launcher would have written."""
    with store.transaction() as connection:
        connection.execute(
            """
            INSERT INTO runs (run_id, role, status, started_at, pid, host)
            VALUES (?, ?, ?, ?, ?, ?);
            """,
            (run_id, role, status, started_at, pid, host),
        )


def _dead_pid() -> int:
    """Return the pid of a subprocess that has already exited."""
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    return process.pid


# -- truncation and payload preparation ---------------------------------


def test_truncate_text_keeps_short_text_and_marks_the_head_only_cut():
    assert truncate_text("hello", 10) == ("hello", False)
    assert truncate_text("hello", 5) == ("hello", False)

    truncated, was_truncated = truncate_text("abcdefghij", 4)
    assert was_truncated is True
    assert truncated == "abcd\n... [truncated 6 chars]"


def test_prepare_event_payload_rejects_unknown_kind():
    with pytest.raises(ValueError):
        prepare_event_payload("not_a_kind", {})


def test_prepare_event_payload_applies_per_kind_field_caps():
    payload = json.loads(
        prepare_event_payload(
            "tool_result",
            {"stream": "stdout", "line": "l" * 1500, "stdout": "s" * 5000},
        )
    )
    assert payload["stream"] == "stdout"
    assert payload["line"] == "l" * 1000 + "\n... [truncated 500 chars]"
    assert payload["stdout"] == "s" * 4000 + "\n... [truncated 1000 chars]"

    error_payload = json.loads(
        prepare_event_payload(
            "error", {"type": "RuntimeError", "message": "m" * 2100, "traceback": "t" * 8100}
        )
    )
    assert error_payload["message"].startswith("m" * 2000)
    assert error_payload["traceback"].startswith("t" * 8000)


def test_prepare_event_payload_serializes_compact_json_and_keeps_unicode():
    serialized = prepare_event_payload("stage", {"stage": "café", "status": "running"})
    assert serialized == '{"stage":"café","status":"running"}'
    assert " " not in serialized


def test_prepare_event_payload_rejects_payload_over_the_byte_cap():
    with pytest.raises(ValueError):
        prepare_event_payload("stage", {"stage": "s", "extra": "d" * 40000})


# -- create_run ----------------------------------------------------------


def test_create_run_defaults_and_explicit_run_id(tmp_path):
    store = _make_store(tmp_path)
    runs = RunStore(store)

    generated = runs.create_run()
    row = runs.get_run(generated)
    assert row is not None
    assert generated.startswith("run_")
    assert len(generated) == 36
    assert row["role"] == "other"
    assert row["status"] == RUN_STATUS_RUNNING
    assert row["attempt"] == 1
    assert row["parent_run_id"] is None
    assert row["pipeline"] is None
    assert row["task_id"] is None
    assert row["ended_at"] is None
    assert row["started_at"].endswith("Z")

    explicit = runs.create_run(
        run_id="run_" + "a" * 32,
        role="worker",
        pipeline="task_groomer",
        task="task-004",
        attempt=3,
        parent_run_id=generated,
    )
    assert explicit == "run_" + "a" * 32
    explicit_row = runs.get_run(explicit)
    assert explicit_row["task_id"] == "task-004"
    assert explicit_row["attempt"] == 3
    assert explicit_row["parent_run_id"] == generated
    assert explicit_row["pipeline"] == "task_groomer"


def test_create_run_coerces_missing_and_off_list_role_to_other(tmp_path):
    store = _make_store(tmp_path)
    runs = RunStore(store)

    missing = runs.create_run(role=None)
    off_list = runs.create_run(role="a_future_role")
    known = runs.create_run(role="memory_manager")

    assert runs.get_run(missing)["role"] == "other"
    assert runs.get_run(off_list)["role"] == "other"
    assert runs.get_run(known)["role"] == "memory_manager"
    assert set(ROLE_VALUES) >= {"other", "worker"}


def test_create_run_validates_status(tmp_path):
    store = _make_store(tmp_path)
    runs = RunStore(store)

    with pytest.raises(ValueError):
        runs.create_run(status="killed")
    with pytest.raises(ValueError):
        runs.create_run(status="not_a_status")


def test_create_run_head_caps_prompt(tmp_path):
    store = _make_store(tmp_path)
    runs = RunStore(store)

    run_id = runs.create_run(prompt="p" * 25000)
    prompt = runs.get_run(run_id)["prompt"]
    assert prompt == "p" * 20000 + "\n... [truncated 5000 chars]"


# -- close_run -----------------------------------------------------------


def test_close_run_marks_a_running_run_terminal(tmp_path):
    store = _make_store(tmp_path)
    runs = RunStore(store)
    run_id = runs.create_run(role="worker")

    assert runs.close_run(run_id, RUN_STATUS_SUCCEEDED, output="done", tokens=123) is True
    row = runs.get_run(run_id)
    assert row["status"] == RUN_STATUS_SUCCEEDED
    assert row["output"] == "done"
    assert row["tokens"] == 123
    assert row["ended_at"] is not None
    assert row["ended_at"].endswith("Z")


def test_close_run_is_idempotent_and_first_close_wins(tmp_path):
    store = _make_store(tmp_path)
    runs = RunStore(store)
    run_id = runs.create_run(role="worker")

    assert runs.close_run(run_id, RUN_STATUS_SUCCEEDED, output="first", tokens=7) is True
    assert runs.close_run(run_id, RUN_STATUS_FAILED, output="second", error="boom") is False

    row = runs.get_run(run_id)
    assert row["status"] == RUN_STATUS_SUCCEEDED
    assert row["output"] == "first"
    assert row["tokens"] == 7
    assert row["error"] is None


def test_close_run_returns_false_for_unknown_run_id(tmp_path):
    store = _make_store(tmp_path)
    runs = RunStore(store)

    assert runs.close_run("run_" + "f" * 32, RUN_STATUS_FAILED) is False


@pytest.mark.parametrize("status", [RUN_STATUS_RUNNING, "killed", "done", ""])
def test_close_run_rejects_non_terminal_and_unknown_statuses(tmp_path, status):
    store = _make_store(tmp_path)
    runs = RunStore(store)
    run_id = runs.create_run(role="worker")

    with pytest.raises(ValueError):
        runs.close_run(run_id, status)
    assert runs.get_run(run_id)["status"] == RUN_STATUS_RUNNING


def test_close_run_accepts_cancelled_and_caps_output_and_error(tmp_path):
    store = _make_store(tmp_path)
    runs = RunStore(store)
    run_id = runs.create_run(role="worker")

    ended_at = datetime.datetime(2026, 12, 20, 13, 4, 5, 678900, tzinfo=datetime.timezone.utc)
    assert runs.close_run(
        run_id,
        RUN_STATUS_CANCELLED,
        output="o" * 25000,
        error="e" * 2500,
        ended_at=ended_at,
    ) is True

    row = runs.get_run(run_id)
    assert row["status"] == RUN_STATUS_CANCELLED
    assert row["ended_at"] == "2026-12-20T13:04:05.678Z"
    assert row["output"] == "o" * 20000 + "\n... [truncated 5000 chars]"
    assert row["error"] == "e" * 2000 + "\n... [truncated 500 chars]"


# -- append_event --------------------------------------------------------


def test_append_event_allocates_monotonic_seq_per_run(tmp_path):
    store = _make_store(tmp_path)
    runs = RunStore(store)
    first = runs.create_run(role="worker")
    second = runs.create_run(role="worker")

    assert runs.append_event(first, "stage", {"stage": "a", "status": "running"}) == 1
    assert runs.append_event(first, "stage", {"stage": "b", "status": "running"}) == 2
    assert runs.append_event(second, "stage", {"stage": "a", "status": "running"}) == 1
    assert runs.append_event(first, "stage", {"stage": "c", "status": "running"}) == 3

    assert [event["seq"] for event in runs.list_events(first)] == [1, 2, 3]
    assert [event["seq"] for event in runs.list_events(second)] == [1]


def test_append_event_serializes_json_and_keeps_string_payloads(tmp_path):
    store = _make_store(tmp_path)
    runs = RunStore(store)
    run_id = runs.create_run(role="worker")

    runs.append_event(run_id, "tool_call", {"tool": "shell", "command": "ls"})
    runs.append_event(run_id, "stage", ["a", "b"])
    runs.append_event(run_id, "prompt", '{"already":"serialized"}')

    events = runs.list_events(run_id)
    assert events[0]["kind"] == "tool_call"
    assert events[0]["payload_json"] == '{"tool":"shell","command":"ls"}'
    assert events[1]["payload_json"] == '["a","b"]'
    assert events[2]["payload_json"] == '{"already":"serialized"}'
    assert set(events[0]) == {"run_id", "seq", "ts", "kind", "payload_json"}
    assert events[0]["run_id"] == run_id


def test_append_event_caps_and_truncates_capped_fields(tmp_path):
    store = _make_store(tmp_path)
    runs = RunStore(store)
    run_id = runs.create_run(role="worker")

    runs.append_event(run_id, "prompt", {"chars": 900, "preview": "x" * 900})
    payload = json.loads(runs.list_events(run_id)[0]["payload_json"])
    assert payload["chars"] == 900
    assert payload["preview"] == "x" * 500 + "\n... [truncated 400 chars]"


def test_append_event_rejects_unknown_kind(tmp_path):
    store = _make_store(tmp_path)
    runs = RunStore(store)
    run_id = runs.create_run(role="worker")

    with pytest.raises(ValueError):
        runs.append_event(run_id, "not_a_kind", {})
    assert runs.list_events(run_id) == []
    assert "tool_result" in EVENT_KINDS


def test_append_event_uses_supplied_timestamp(tmp_path):
    store = _make_store(tmp_path)
    runs = RunStore(store)
    run_id = runs.create_run(role="worker")

    runs.append_event(
        run_id,
        "stage",
        {"stage": "s", "status": "running"},
        ts=datetime.datetime(2026, 12, 20, 11, 59, 59, 123456, tzinfo=datetime.timezone.utc),
    )
    assert runs.list_events(run_id)[0]["ts"] == "2026-12-20T11:59:59.123Z"


# -- reads ---------------------------------------------------------------


def test_get_run_returns_none_for_unknown_run_id(tmp_path):
    store = _make_store(tmp_path)
    runs = RunStore(store)

    assert runs.get_run("run_" + "0" * 32) is None


def test_list_runs_applies_filters_and_orders_newest_first(tmp_path):
    store = _make_store(tmp_path)
    runs = RunStore(store)
    _insert_run(store, "run_old", role="worker", started_at=_iso(600))
    _insert_run(store, "run_mid", role="worker", started_at=_iso(300))
    _insert_run(
        store,
        "run_new",
        role="orchestrator",
        status=RUN_STATUS_SUCCEEDED,
        started_at=_iso(60),
    )
    _insert_run(store, "run_child", role="worker", started_at=_iso(30))
    with store.transaction() as connection:
        connection.execute(
            "UPDATE runs SET parent_run_id = ?, pipeline = ? WHERE run_id = ?;",
            ("run_mid", "task_groomer", "run_child"),
        )

    assert [row["run_id"] for row in runs.list_runs()] == [
        "run_child",
        "run_new",
        "run_mid",
        "run_old",
    ]
    assert [row["run_id"] for row in runs.list_runs(active_only=True)] == [
        "run_child",
        "run_mid",
        "run_old",
    ]
    assert [row["run_id"] for row in runs.list_runs(status=RUN_STATUS_SUCCEEDED)] == [
        "run_new"
    ]
    assert [row["run_id"] for row in runs.list_runs(role="orchestrator")] == ["run_new"]
    assert [row["run_id"] for row in runs.list_runs(pipeline="task_groomer")] == [
        "run_child"
    ]
    assert [row["run_id"] for row in runs.list_runs(parent_run_id="run_mid")] == [
        "run_child"
    ]
    assert [row["run_id"] for row in runs.list_runs(limit=2)] == ["run_child", "run_new"]
    assert set(runs.list_runs(limit=1)[0]) >= {"run_id", "role", "status", "started_at"}


def test_list_runs_default_limit_is_100(tmp_path):
    store = _make_store(tmp_path)
    runs = RunStore(store)
    with store.transaction() as connection:
        for index in range(105):
            connection.execute(
                "INSERT INTO runs (run_id, role, status, started_at) VALUES (?, ?, ?, ?);",
                (f"run_{index:032d}", "worker", RUN_STATUS_RUNNING, _iso(1000 - index)),
            )

    assert len(runs.list_runs()) == 100
    assert len(runs.list_runs(limit=200)) == 105


def test_list_events_orders_by_seq_and_honours_after_seq_and_limit(tmp_path):
    store = _make_store(tmp_path)
    runs = RunStore(store)
    run_id = runs.create_run(role="worker")
    other = runs.create_run(role="worker")
    for index in range(5):
        runs.append_event(run_id, "stage", {"stage": str(index), "status": "running"})
    runs.append_event(other, "stage", {"stage": "other", "status": "running"})

    assert [event["seq"] for event in runs.list_events(run_id)] == [1, 2, 3, 4, 5]
    assert [event["seq"] for event in runs.list_events(run_id, after_seq=3)] == [4, 5]
    assert [event["seq"] for event in runs.list_events(run_id, limit=2)] == [1, 2]
    assert [event["seq"] for event in runs.list_events(run_id, after_seq=2, limit=2)] == [
        3,
        4,
    ]
    assert runs.list_events("run_" + "9" * 32) == []


# -- staleness -----------------------------------------------------------


def test_find_stale_runs_requires_threshold_seconds_keyword(tmp_path):
    store = _make_store(tmp_path)
    runs = RunStore(store)

    with pytest.raises(TypeError):
        runs.find_stale_runs()  # type: ignore[call-arg]


def test_find_stale_runs_applies_timestamp_and_pid_liveness_rules(tmp_path):
    store = _make_store(tmp_path)
    runs = RunStore(store)
    local_host = socket.gethostname()

    _insert_run(store, "run_old_dead_pid", started_at=_iso(600), pid=_dead_pid())
    _insert_run(
        store,
        "run_old_dead_pid_local_host",
        started_at=_iso(600),
        pid=_dead_pid(),
        host=local_host,
    )
    _insert_run(store, "run_old_alive_pid", started_at=_iso(600), pid=os.getpid())
    _insert_run(store, "run_fresh", started_at=_iso(30), pid=os.getpid())
    _insert_run(store, "run_fresh_null_pid", started_at=_iso(30), pid=None)
    _insert_run(
        store,
        "run_old_finished",
        status=RUN_STATUS_SUCCEEDED,
        started_at=_iso(600),
        pid=_dead_pid(),
    )
    _insert_run(
        store,
        "run_old_cancelled",
        status=RUN_STATUS_CANCELLED,
        started_at=_iso(600),
    )
    _insert_run(store, "run_old_null_pid", started_at=_iso(600), pid=None)
    _insert_run(
        store,
        "run_old_foreign_host",
        started_at=_iso(600),
        pid=os.getpid(),
        host="some-other-host.invalid",
    )

    stale = runs.find_stale_runs(NOW, threshold_seconds=120)

    assert [record.run_id for record in stale] == [
        "run_old_dead_pid",
        "run_old_dead_pid_local_host",
        "run_old_foreign_host",
        "run_old_null_pid",
    ]
    assert all(isinstance(record, RunRecord) for record in stale)
    assert all(record.status == RUN_STATUS_RUNNING for record in stale)
    assert set(stale[0].__dict__) == {
        "run_id",
        "parent_run_id",
        "role",
        "pipeline",
        "task_id",
        "attempt",
        "status",
        "started_at",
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
    }


def test_find_stale_runs_orders_by_started_at_then_run_id(tmp_path):
    store = _make_store(tmp_path)
    runs = RunStore(store)
    _insert_run(store, "run_b", started_at=_iso(600), pid=None)
    _insert_run(store, "run_a", started_at=_iso(600), pid=None)
    _insert_run(store, "run_oldest", started_at=_iso(900), pid=None)

    stale = runs.find_stale_runs(NOW, threshold_seconds=120)

    assert [record.run_id for record in stale] == ["run_oldest", "run_a", "run_b"]


# -- role counts ---------------------------------------------------------


def test_role_counts_reports_active_inactive_total_and_other_bucket(tmp_path):
    store = _make_store(tmp_path)
    runs = RunStore(store)

    runs.create_run(role="worker")
    succeeded = runs.create_run(role="worker")
    runs.close_run(succeeded, RUN_STATUS_SUCCEEDED)
    runs.create_run(role="orchestrator")
    unknown = runs.create_run(role="a_future_role")
    runs.close_run(unknown, RUN_STATUS_FAILED, error="boom")

    counts = {row["role"]: row for row in runs.role_counts()}

    assert [row["role"] for row in runs.role_counts()] == [
        "orchestrator",
        "other",
        "worker",
    ]
    assert counts["worker"] == {"role": "worker", "active": 1, "inactive": 1, "total": 2}
    assert counts["orchestrator"] == {
        "role": "orchestrator",
        "active": 1,
        "inactive": 0,
        "total": 1,
    }
    assert counts["other"] == {"role": "other", "active": 0, "inactive": 1, "total": 1}


# -- sibling-run concurrency --------------------------------------------


def test_two_threads_appending_to_sibling_runs_keep_contiguous_seqs(tmp_path):
    store = _make_store(tmp_path)
    runs = RunStore(store)
    parent_id = runs.create_run(role="orchestrator", pipeline="task_groomer")
    siblings = [
        runs.create_run(role="worker", parent_run_id=parent_id, task="task-004"),
        runs.create_run(role="worker", parent_run_id=parent_id, task="task-005"),
    ]
    events_per_run = 10
    barrier = threading.Barrier(len(siblings))
    assigned: dict[str, list[int]] = {run_id: [] for run_id in siblings}
    failures: list[BaseException] = []

    def _append(run_id: str) -> None:
        try:
            barrier.wait(timeout=30)
            for index in range(events_per_run):
                seq = runs.append_event(
                    run_id, "stage", {"stage": f"stage-{index}", "status": "running"}
                )
                assigned[run_id].append(seq)
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
            failures.append(exc)

    threads = [
        threading.Thread(target=_append, args=(run_id,)) for run_id in siblings
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert failures == []
    for run_id in siblings:
        expected = list(range(1, events_per_run + 1))
        assert sorted(assigned[run_id]) == expected
        assert [event["seq"] for event in runs.list_events(run_id)] == expected

    assert len(runs.list_runs(parent_run_id=parent_id)) == len(siblings)
