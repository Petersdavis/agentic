"""Tests for the run board panel (``src/ui/run_board.py``).

The registry fixture is built the same way ``tests/test_run_board_data.py``
builds it — the real migration (``storage.migrations.BUILTIN_MIGRATIONS``) into
``tmp_path``, then ``runs`` / ``run_events`` rows — so every rendering assertion
here runs against the shipped schema and through the read-only data layer.

Covered here: the board columns, the 0002 section 4 elapsed formats, the detail
pane and its ``seq``-ordered tool-call timeline, the per-role counts, the live
refresh loop (a newly created run and a completed-run status transition appear
without a manual reload), selection stability by ``run_id``, the missing-database
/ absent-tables / ``:memory:`` exit behaviour, ``sqlite3.OperationalError``
tolerance, the non-positive ``--refresh-interval`` usage error, the ``--once``
snapshot, the ``cli.cli`` dispatch, and the static guards (no write SQL keyword,
no model client import, no thread, no ``sqlite3.connect``).
"""

from __future__ import annotations

import ast
import datetime
import json
import re
import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from cli import cli as cli_module  # noqa: E402
from storage.connection import connect_enforced  # noqa: E402
from storage.migrations import (  # noqa: E402
    BUILTIN_MIGRATIONS,
    apply_pending_migrations,
)
from storage.sqlite import resolve_db_path  # noqa: E402
import ui  # noqa: E402
import ui.run_board as run_board  # noqa: E402
from ui.run_board import (  # noqa: E402
    render_role_counts,
    render_run_board,
    render_run_detail,
    run_board_loop,
    run_run_board,
)
from ui.run_board_data import (  # noqa: E402
    BoardRun,
    RoleCount,
    RunDetail,
    RunEventRow,
)

MODULE_PATH = SRC / "ui" / "run_board.py"

#: Em dash used for an unknown cell (0002 section 4 elapsed rule).
EM_DASH = "\u2014"


# -- fixtures -----------------------------------------------------------


def _iso(moment: datetime.datetime) -> str:
    """Format an instant per the 0001 UTC ISO-8601 millisecond convention."""
    utc = moment.astimezone(datetime.timezone.utc)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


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
            ts if ts is not None else _iso(_now()),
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


def _write(db_path: Path, work) -> None:
    """Run ``work`` against a write connection to the registry (the writer side)."""
    connection = connect_enforced(db_path)
    try:
        work(connection)
        connection.commit()
    finally:
        connection.close()


def _terminal_run(
    run_id: str,
    *,
    started: datetime.datetime,
    elapsed_seconds: float,
    **extra: object,
) -> dict:
    """Build one terminal ``runs`` row whose elapsed value is exactly known."""
    ended = started + datetime.timedelta(seconds=elapsed_seconds)
    values = {
        "run_id": run_id,
        "role": "worker",
        "pipeline": "worker_agent",
        "task_id": "task-010",
        "attempt": 1,
        "status": "succeeded",
        "started_at": _iso(started),
        "ended_at": _iso(ended),
    }
    values.update(extra)
    return values


def _board_row(text: str, run_id: str) -> list[str]:
    """Return the table cells of the row whose first cell is ``run_id``."""
    for line in text.splitlines():
        if line.split(" ")[0] == run_id:
            return re.split(r"\s{2,}", line.strip())
    raise AssertionError(f"no table row for {run_id!r} in:\n{text}")


def _board_cell(text: str, run_id: str, index: int) -> str:
    """Return one cell of ``run_id``'s row, or ``""`` for a blank trailing cell."""
    cells = _board_row(text, run_id)
    return cells[index] if index < len(cells) else ""


# -- public surface -----------------------------------------------------


def test_module_exposes_the_recorded_entrypoints():
    for name in (
        "render_run_board",
        "render_run_detail",
        "render_role_counts",
        "run_board_loop",
        "run_run_board",
        "main",
    ):
        assert callable(getattr(run_board, name)), f"missing entrypoint: {name}"


def test_run_run_board_signature_matches_adr_0002_section_1():
    import inspect

    signature = inspect.signature(run_run_board)
    assert list(signature.parameters) == [
        "db_path",
        "refresh_interval",
        "stale_after",
        "once",
    ]
    assert signature.parameters["db_path"].default is None
    assert signature.parameters["refresh_interval"].default == 1.0
    assert signature.parameters["stale_after"].default == 120.0
    assert signature.parameters["once"].default is False


def test_run_board_loop_signature_matches_the_api():
    import inspect

    signature = inspect.signature(run_board_loop)
    assert list(signature.parameters) == [
        "data_source",
        "refresh_interval",
        "iterations",
        "output",
    ]
    assert signature.parameters["data_source"].default is None
    assert signature.parameters["refresh_interval"].default is None
    assert signature.parameters["iterations"].default is None
    assert signature.parameters["output"].default is print
    assert signature.parameters["refresh_interval"].kind is inspect.Parameter.KEYWORD_ONLY
    assert signature.parameters["iterations"].kind is inspect.Parameter.KEYWORD_ONLY
    assert signature.parameters["output"].kind is inspect.Parameter.KEYWORD_ONLY


def test_ui_package_reexports_the_board_entrypoint_plus_the_data_layer():
    assert "run_run_board" in ui.__all__
    assert ui.run_run_board is run_run_board
    for name in (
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
    ):
        assert name in ui.__all__
    for name in ui.__all__:
        assert hasattr(ui, name), f"ui.__all__ names a missing attribute: {name}"


# -- the board ----------------------------------------------------------


def test_board_rows_render_role_pipeline_task_status_elapsed_and_attempt(tmp_path):
    def fill(connection):
        _insert_run(
            connection,
            run_id="run_pipeline",
            role="worker",
            pipeline="worker_agent",
            task_id="task-010",
            attempt=2,
            status="succeeded",
            started_at="2026-12-20T10:00:00.000Z",
            ended_at="2026-12-20T11:07:41.000Z",
        )
        _insert_run(
            connection,
            run_id="run_bare",
            role="reviewer",
            task_id="task-011",
            attempt=1,
            status="running",
            started_at=_iso(_now() - datetime.timedelta(seconds=5)),
        )

    db_path = _build_registry(tmp_path, fill=fill)
    from ui.run_board_data import list_board_runs

    text = render_run_board(list_board_runs(db_path))

    assert "ROLE/PIPELINE" in text
    assert "ELAPSED" in text
    assert "ATTEMPT" in text
    assert "STALE" in text

    pipeline_row = _board_row(text, "run_pipeline")
    assert pipeline_row[1] == "worker_agent/worker"  # 0001 pipeline/role form
    assert pipeline_row[2] == "task-010"
    assert pipeline_row[3] == "succeeded"
    assert pipeline_row[4] == "1:07:41"
    assert pipeline_row[5] == "2"
    assert _board_cell(text, "run_pipeline", 6) == ""  # not stale

    bare_row = _board_row(text, "run_bare")
    assert bare_row[1] == "reviewer"  # no pipeline -> role alone
    assert bare_row[2] == "task-011"
    assert bare_row[3] == "running"
    assert bare_row[5] == "1"
    assert _board_cell(text, "run_bare", 6) == ""


def test_board_marks_a_stale_running_row(tmp_path):
    def fill(connection):
        _insert_run(
            connection,
            run_id="run_stale",
            role="worker",
            task_id="task-001",
            attempt=1,
            status="running",
            started_at=_iso(_now() - datetime.timedelta(hours=3)),
        )
        _insert_run(
            connection,
            run_id="run_live",
            role="worker",
            task_id="task-002",
            attempt=1,
            status="running",
            started_at=_iso(_now()),
            pid=None,
        )

    db_path = _build_registry(tmp_path, fill=fill)
    from ui.run_board_data import list_board_runs

    text = render_run_board(list_board_runs(db_path))

    assert _board_cell(text, "run_stale", 6) == "stale"
    assert _board_cell(text, "run_live", 6) == ""
    # The label is the stale marker only: 0002 section 5's "stale (pid
    # unknown)" wording needs the pid, which BoardRun does not carry.
    assert "pid unknown" not in text


def test_board_elapsed_column_uses_the_0002_section_4_formats(tmp_path):
    started = datetime.datetime(2026, 12, 20, 10, 0, 0, tzinfo=datetime.timezone.utc)

    def fill(connection):
        _insert_run(
            connection,
            **_terminal_run("run_secs", started=started, elapsed_seconds=59),
        )
        _insert_run(
            connection,
            **_terminal_run("run_hour", started=started, elapsed_seconds=3600),
        )
        _insert_run(
            connection,
            **_terminal_run("run_hour_secs", started=started, elapsed_seconds=3661),
        )
        _insert_run(
            connection,
            **_terminal_run(
                "run_thirteen_hours",
                started=started,
                elapsed_seconds=13 * 3600 + 2 * 60,
            ),
        )

    db_path = _build_registry(tmp_path, fill=fill)
    from ui.run_board_data import list_board_runs

    text = render_run_board(list_board_runs(db_path))

    assert _board_row(text, "run_secs")[4] == "0:59"
    assert _board_row(text, "run_hour")[4] == "1:00:00"
    assert _board_row(text, "run_hour_secs")[4] == "1:01:01"
    assert _board_row(text, "run_thirteen_hours")[4] == "13:02:00"  # not wrapped at 24
    assert "." not in _board_row(text, "run_hour_secs")[4]  # no sub-second digits


def test_board_renders_an_em_dash_for_an_unknown_elapsed_value(tmp_path):
    def fill(connection):
        # A terminal row without ended_at is a contract violation: the data
        # layer reports the duration as unknown rather than inventing one.
        _insert_run(
            connection,
            run_id="run_unknown",
            role="worker",
            task_id="task-010",
            attempt=1,
            status="failed",
            started_at="2026-12-20T10:00:00.000Z",
            ended_at=None,
        )

    db_path = _build_registry(tmp_path, fill=fill)
    from ui.run_board_data import list_board_runs

    (row,) = list_board_runs(db_path)
    assert row.elapsed_seconds is None
    assert _board_row(render_run_board([row]), "run_unknown")[4] == EM_DASH


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (0, "0:00"),
        (7, "0:07"),
        (59, "0:59"),
        (60, "1:00"),
        (2531, "42:11"),
        (3599, "59:59"),
        (3600, "1:00:00"),
        (3661, "1:01:01"),
        (46740, "12:59:00"),
        (13 * 3600 + 2 * 60, "13:02:00"),
        (100 * 3600, "100:00:00"),
        (59.9, "0:59"),
        (-5, "0:00"),
        (None, EM_DASH),
    ],
)
def test_elapsed_formatting_boundaries(seconds, expected):
    run = BoardRun(
        run_id="run_x",
        role="worker",
        pipeline=None,
        task_id="task-010",
        status="running",
        attempt=1,
        started_at=None,
        ended_at=None,
        elapsed_seconds=seconds,
        is_stale=False,
    )
    assert _board_row(render_run_board([run]), "run_x")[4] == expected


def test_empty_board_renders_the_empty_state():
    text = render_run_board([])
    assert "no runs recorded" in text
    assert "ROLE/PIPELINE" in text
    assert render_run_board(None) == text


# -- the detail pane ----------------------------------------------------


def test_detail_pane_renders_prompt_output_error_and_ordered_timeline(tmp_path):
    def fill(connection):
        _insert_run(
            connection,
            run_id="run_detail",
            role="worker",
            pipeline="worker_agent",
            task_id="task-010",
            attempt=3,
            status="failed",
            started_at="2026-12-20T10:00:00.000Z",
            ended_at="2026-12-20T11:07:41.000Z",
            prompt="fix the run board",
            output="partial output",
            error="boom: exit 1",
        )
        # Inserted out of seq order on purpose: the timeline must still read 1, 2, 3.
        _insert_event(
            connection,
            "run_detail",
            3,
            kind="stage",
            payload={"stage": "done"},
            ts="2026-12-20T10:00:03.000Z",
        )
        _insert_event(
            connection,
            "run_detail",
            1,
            kind="tool_call",
            payload={"name": "read_file", "path": "README.md"},
            ts="2026-12-20T10:00:01.000Z",
        )
        _insert_event(
            connection,
            "run_detail",
            2,
            kind="tool_result",
            payload={"ok": True, "chars": 120},
            ts="2026-12-20T10:00:02.000Z",
        )

    db_path = _build_registry(tmp_path, fill=fill)
    from ui.run_board_data import get_run_detail

    detail = get_run_detail("run_detail", db_path)
    assert detail is not None
    text = render_run_detail(detail)

    assert "Run: run_detail" in text
    assert "Role/Pipeline: worker_agent/worker" in text
    assert "Task: task-010" in text
    assert "Status: failed" in text
    assert "Elapsed: 1:07:41" in text
    assert "Attempt: 3" in text

    assert "fix the run board" in text
    assert "partial output" in text
    assert "boom: exit 1" in text

    assert "Timeline:" in text
    assert text.index("tool_call") < text.index("tool_result") < text.index("stage")
    assert "read_file" in text
    assert "README.md" in text
    assert "2026-12-20T10:00:01.000Z" in text
    # One line per event, each carrying seq, ts, kind and a compact summary.
    timeline_lines = [
        line
        for line in text.splitlines()
        if line.strip().startswith(("1 ", "2 ", "3 "))
    ]
    assert len(timeline_lines) == 3
    assert [line.split()[0] for line in timeline_lines] == ["1", "2", "3"]


def test_detail_renderer_orders_events_by_seq_whatever_the_input_order():
    run = BoardRun(
        run_id="run_order",
        role="worker",
        pipeline=None,
        task_id="task-010",
        status="succeeded",
        attempt=1,
        started_at=None,
        ended_at=None,
        elapsed_seconds=10.0,
        is_stale=False,
    )
    events = (
        RunEventRow(seq=9, kind="third", payload={"n": 3}, ts="2026-12-20T10:00:09.000Z"),
        RunEventRow(seq=2, kind="first", payload={"n": 1}, ts="2026-12-20T10:00:02.000Z"),
        RunEventRow(seq=5, kind="second", payload={"n": 2}, ts="2026-12-20T10:00:05.000Z"),
    )
    text = render_run_detail(
        RunDetail(run=run, prompt="p", output="o", error=None, events=events)
    )
    assert text.index("first") < text.index("second") < text.index("third")


def test_detail_pane_tolerates_a_run_without_prompt_output_error_or_events(tmp_path):
    def fill(connection):
        _insert_run(
            connection,
            run_id="run_bare",
            role="worker",
            task_id="task-010",
            attempt=1,
            status="running",
            started_at=_iso(_now()),
            prompt=None,
            output=None,
            error=None,
        )

    db_path = _build_registry(tmp_path, fill=fill)
    from ui.run_board_data import get_run_detail

    detail = get_run_detail("run_bare", db_path)
    assert detail is not None
    assert detail.prompt is None and detail.output is None and detail.error is None
    assert detail.events == ()

    text = render_run_detail(detail)
    assert "Run: run_bare" in text
    assert "Prompt:" in text
    assert "Output:" in text
    assert "Error:" in text
    assert "(none)" in text
    assert "(no events)" in text


def test_detail_pane_renders_a_no_run_selected_state():
    assert render_run_detail(None) == "no run selected"


def test_detail_pane_tolerates_a_mapping_with_missing_optional_fields():
    text = render_run_detail(
        {
            "run": {"run_id": "run_map", "role": "worker", "pipeline": "pipe"},
            "prompt": None,
            "events": (),
        }
    )
    assert "Run: run_map" in text
    assert "Role/Pipeline: pipe/worker" in text
    assert "(none)" in text
    assert "(no events)" in text


def test_renderers_accept_mappings_as_well_as_dataclasses():
    text = render_run_board(
        [
            {
                "run_id": "run_map",
                "role": "worker",
                "pipeline": "pipe",
                "task": "task-010",
                "status": "running",
                "elapsed_seconds": 3661,
                "attempt": 2,
                "is_stale": True,
            }
        ]
    )
    row = _board_row(text, "run_map")
    assert row[1] == "pipe/worker"
    assert row[2] == "task-010"  # the recorded `task` field also resolves
    assert row[4] == "1:01:01"
    assert row[6] == "stale"

    counts_text = render_role_counts(
        [{"role": "worker", "active": 1, "inactive": 2, "instances": 3}]
    )
    assert "worker" in counts_text
    assert "1" in counts_text and "2" in counts_text and "3" in counts_text


# -- per-role counts ----------------------------------------------------


def test_role_counts_render_active_inactive_and_instances(tmp_path):
    def fill(connection):
        _insert_run(
            connection,
            run_id="run_a1",
            role="worker",
            status="running",
            started_at=_iso(_now()),
        )
        _insert_run(
            connection,
            run_id="run_a2",
            role="worker",
            status="running",
            started_at=_iso(_now()),
        )
        _insert_run(
            connection,
            run_id="run_b1",
            role="worker",
            status="succeeded",
            started_at="2026-12-20T10:00:00.000Z",
            ended_at="2026-12-20T10:00:05.000Z",
        )
        _insert_run(
            connection,
            run_id="run_c1",
            role="reviewer",
            status="failed",
            started_at="2026-12-20T10:00:00.000Z",
            ended_at="2026-12-20T10:00:05.000Z",
        )

    db_path = _build_registry(tmp_path, fill=fill)
    from ui.run_board_data import get_role_counts

    counts = get_role_counts(db_path)
    assert counts == [
        RoleCount(role="reviewer", active=0, inactive=1, instances=1),
        RoleCount(role="worker", active=2, inactive=1, instances=3),
    ]

    text = render_role_counts(counts)
    assert "ROLE" in text and "ACTIVE" in text and "INACTIVE" in text
    assert "INSTANCES" in text
    reviewer = _board_row(text, "reviewer")
    assert reviewer[1:] == ["0", "1", "1"]
    worker = _board_row(text, "worker")
    assert worker[1:] == ["2", "1", "3"]


def test_role_counts_render_an_empty_state():
    text = render_role_counts([])
    assert "INSTANCES" in text
    assert "no runs recorded" in text


# -- live refresh -------------------------------------------------------


class _TickSource:
    """Real board data source with a registry mutation applied on chosen ticks."""

    def __init__(self, db_path: Path, mutations: dict[int, object]) -> None:
        self._inner = run_board._BoardDataSource(str(db_path))
        self.database_path = str(db_path)
        self._mutations = mutations
        self.ticks = 0

    def read(self, selected_run_id=None):
        index = self.ticks
        self.ticks += 1
        mutation = self._mutations.get(index)
        if mutation is not None:
            mutation()
        return self._inner.read(selected_run_id)


def test_live_refresh_shows_a_new_run_and_a_completed_run_transition(tmp_path):
    started = _now()

    def fill(connection):
        _insert_run(
            connection,
            run_id="run_first",
            role="worker",
            pipeline="worker_agent",
            task_id="task-010",
            attempt=1,
            status="running",
            started_at=_iso(started),
        )

    db_path = _build_registry(tmp_path, fill=fill)

    def second_tick():
        # A concurrent writer closes the first run and creates a new one.
        def work(connection):
            connection.execute(
                "UPDATE runs SET status = ?, ended_at = ?, output = ? "
                "WHERE run_id = ?;",
                ("succeeded", _iso(_now()), "done", "run_first"),
            )
            _insert_run(
                connection,
                run_id="run_new",
                role="reviewer",
                pipeline="review_agent",
                task_id="task-011",
                attempt=1,
                status="running",
                started_at=_iso(_now()),
            )

        _write(db_path, work)

    source = _TickSource(db_path, {1: second_tick})
    output: list[str] = []
    run_board_loop(
        source,
        refresh_interval=0.001,
        iterations=2,
        output=output.append,
    )

    assert len(output) == 2
    assert source.ticks == 2

    first, second = output
    assert "run_first" in first
    assert "run_new" not in first
    assert _board_row(first, "run_first")[3] == "running"

    # No manual reload: the second tick picked up both changes by itself.
    assert "run_new" in second
    assert _board_row(second, "run_first")[3] == "succeeded"
    assert _board_row(second, "run_new")[3] == "running"
    assert "reviewer" in second
    assert "done" in second  # the closed run's output reached the detail pane


def test_live_refresh_loop_runs_over_a_real_registry_path(tmp_path):
    def fill(connection):
        _insert_run(
            connection,
            run_id="run_only",
            role="worker",
            task_id="task-010",
            attempt=1,
            status="running",
            started_at=_iso(_now()),
        )

    db_path = _build_registry(tmp_path, fill=fill)
    output: list[str] = []
    run_board_loop(str(db_path), refresh_interval=0.001, iterations=1, output=output.append)

    assert len(output) == 1
    assert str(db_path) in output[0]
    assert "run_only" in output[0]
    assert "worker" in output[0]


def test_selection_is_kept_stable_by_run_id_and_clamps_when_it_disappears(tmp_path):
    now = _now()
    older = now - datetime.timedelta(hours=1)
    newer = now - datetime.timedelta(seconds=60)

    def fill(connection):
        _insert_run(
            connection,
            run_id="run_old",
            role="worker",
            task_id="task-010",
            attempt=1,
            status="succeeded",
            started_at=_iso(older),
            ended_at=_iso(older + datetime.timedelta(seconds=5)),
        )
        _insert_run(
            connection,
            run_id="run_new",
            role="worker",
            task_id="task-011",
            attempt=1,
            status="running",
            started_at=_iso(newer),
        )

    db_path = _build_registry(tmp_path, fill=fill)
    source = run_board._BoardDataSource(str(db_path))
    state = run_board._BoardState()

    first = state.tick(source)
    assert first.selected_run_id == "run_new"  # newest row first
    assert "Run: run_new" in render_run_detail(first.detail)

    # The operator selects the older run ...
    moved = state.move(source, 1)
    assert moved.selected_run_id == "run_old"
    assert "Run: run_old" in render_run_detail(moved.detail)

    # ... and a newly created run appearing above it must not steal the selection.
    _write(
        db_path,
        lambda connection: _insert_run(
            connection,
            run_id="run_newest",
            role="reviewer",
            task_id="task-012",
            attempt=1,
            status="running",
            started_at=_iso(_now()),
        ),
    )
    after_new_run = state.tick(source)
    assert after_new_run.selected_run_id == "run_old"
    assert _row_ids_in(after_new_run) == ["run_newest", "run_new", "run_old"]
    assert "Run: run_old" in render_run_detail(after_new_run.detail)

    # Once the selected run is gone the selection clamps to the first row.
    _write(
        db_path,
        lambda connection: connection.execute(
            "DELETE FROM runs WHERE run_id = ?;", ("run_old",)
        ),
    )
    after_vanish = state.tick(source)
    assert after_vanish.selected_run_id == "run_newest"
    assert "Run: run_newest" in render_run_detail(after_vanish.detail)


def _row_ids_in(snapshot) -> list[str]:
    return [run.run_id for run in snapshot.runs]


# -- degraded reads -----------------------------------------------------


def test_missing_database_renders_the_empty_board_and_creates_nothing(
    tmp_path, capsys
):
    missing = tmp_path / "nope" / "missing.db"

    code = run_run_board(db_path=str(missing), once=True)

    captured = capsys.readouterr()
    assert code == 0
    assert "no runs recorded" in captured.out
    assert "database not found" in captured.out
    assert str(missing) in captured.out
    assert not missing.exists()
    assert not missing.parent.exists(), "the board must not create a directory"


def test_database_without_registry_tables_renders_the_empty_state(tmp_path, capsys):
    db_path = tmp_path / "empty.db"
    connection = connect_enforced(db_path)
    connection.close()

    code = run_run_board(db_path=str(db_path), once=True)

    captured = capsys.readouterr()
    assert code == 0
    assert "no runs recorded" in captured.out
    assert "Traceback" not in captured.out
    assert db_path.exists(), "an existing database file is left alone"


def test_memory_database_returns_zero_and_never_calls_the_data_layer(
    tmp_path, capsys, monkeypatch
):
    calls: list[str] = []

    def _forbidden(*args, **kwargs):
        calls.append("called")
        raise AssertionError("the data layer must not be called for :memory:")

    for name in ("list_board_runs", "get_run_detail", "get_role_counts"):
        assert hasattr(run_board, name), f"run_board does not import {name}"
        monkeypatch.setattr(run_board, name, _forbidden)

    def _forbidden_read(self, selected_run_id=None):
        return _forbidden()

    monkeypatch.setattr(run_board._BoardDataSource, "read", _forbidden_read)

    code = run_run_board(db_path=":memory:", once=True)

    captured = capsys.readouterr()
    assert code == 0
    assert calls == []
    assert "no runs recorded" in captured.out
    assert ":memory:" in captured.out

    # The interactive flag short-circuits too, without opening a panel.
    assert run_run_board(db_path=":memory:") == 0
    assert calls == []


def test_a_read_error_keeps_the_last_snapshot_and_does_not_end_the_loop(tmp_path):
    def fill(connection):
        _insert_run(
            connection,
            run_id="run_keep",
            role="worker",
            task_id="task-010",
            attempt=1,
            status="running",
            started_at=_iso(_now()),
        )

    db_path = _build_registry(tmp_path, fill=fill)
    inner = run_board._BoardDataSource(str(db_path))
    attempts: list[int] = []

    def read(selected_run_id=None):
        attempts.append(1)
        if len(attempts) == 2:
            raise sqlite3.OperationalError("database is locked")
        if len(attempts) == 3:
            raise sqlite3.OperationalError("database table is locked")
        return inner.read(selected_run_id)

    output: list[str] = []
    run_board_loop(read, refresh_interval=0.001, iterations=4, output=output.append)

    assert len(attempts) == 4  # the loop kept going after both errors
    assert len(output) == 4
    assert "Traceback" not in "\n".join(output)
    assert "run_keep" in output[0]
    # The two failing ticks kept the last successfully rendered snapshot.
    assert output[1] == output[0]
    assert output[2] == output[0]
    assert "run_keep" in output[3]


def test_a_read_error_with_no_previous_snapshot_renders_the_empty_state(tmp_path):
    def read(selected_run_id=None):
        raise sqlite3.OperationalError("database is locked")

    output: list[str] = []
    run_board_loop(read, refresh_interval=0.001, iterations=2, output=output.append)

    assert len(output) == 2
    assert "no runs recorded" in output[0]
    assert "read failed" in output[0]
    assert "database is locked" in output[0]


def test_run_board_loop_rejects_a_non_positive_interval(tmp_path):
    with pytest.raises(ValueError):
        run_board_loop(
            str(tmp_path / "agentic.db"),
            refresh_interval=0,
            iterations=1,
            output=lambda _text: None,
        )


# -- entrypoints, flags and exit codes ----------------------------------


def test_once_renders_a_readable_plain_text_snapshot(tmp_path, capsys):
    def fill(connection):
        _insert_run(
            connection,
            run_id="run_once",
            role="worker",
            pipeline="worker_agent",
            task_id="task-010",
            attempt=1,
            status="failed",
            started_at="2026-12-20T10:00:00.000Z",
            ended_at="2026-12-20T11:07:41.000Z",
            prompt="build the board",
            output="nearly there",
            error="boom",
        )
        _insert_event(
            connection,
            "run_once",
            1,
            kind="tool_call",
            payload={"name": "read_file", "path": "src/ui/run_board.py"},
            ts="2026-12-20T10:00:01.000Z",
        )

    db_path = _build_registry(tmp_path, fill=fill)

    code = run_run_board(db_path=str(db_path), once=True)

    captured = capsys.readouterr()
    assert code == 0
    assert str(db_path) in captured.out
    assert "snapshot=" in captured.out
    assert "ROLE/PIPELINE" in captured.out
    assert "worker_agent/worker" in captured.out
    assert "1:07:41" in captured.out
    assert "INSTANCES" in captured.out
    assert "Run: run_once" in captured.out
    assert "build the board" in captured.out
    assert "nearly there" in captured.out
    assert "boom" in captured.out
    assert "tool_call" in captured.out
    assert "read_file" in captured.out
    assert "\x1b[" not in captured.out  # no ANSI escapes in the plain snapshot


def test_once_on_an_empty_registry_omits_the_detail_pane(tmp_path, capsys):
    db_path = _build_registry(tmp_path)

    assert run_run_board(db_path=str(db_path), once=True) == 0

    captured = capsys.readouterr()
    assert "no runs recorded" in captured.out
    assert "no run selected" not in captured.out


@pytest.mark.parametrize("interval", [0, 0.0, -1, -0.5, float("nan")])
def test_run_run_board_rejects_a_non_positive_refresh_interval(
    tmp_path, capsys, interval
):
    db_path = _build_registry(tmp_path)

    code = run_run_board(db_path=str(db_path), refresh_interval=interval, once=True)

    captured = capsys.readouterr()
    assert code == 2
    assert "--refresh-interval" in captured.err
    assert "positive" in captured.err


def test_module_main_rejects_a_non_positive_refresh_interval(tmp_path):
    db_path = _build_registry(tmp_path)
    for bad in ("0", "-2"):
        with pytest.raises(SystemExit) as raised:
            run_board.main(["--db", str(db_path), "--refresh-interval", bad, "--once"])
        assert raised.value.code == 2


def test_module_main_renders_a_once_snapshot(tmp_path, capsys):
    def fill(connection):
        _insert_run(
            connection,
            run_id="run_main",
            role="worker",
            task_id="task-010",
            attempt=1,
            status="succeeded",
            started_at="2026-12-20T10:00:00.000Z",
            ended_at="2026-12-20T10:00:30.000Z",
        )

    db_path = _build_registry(tmp_path, fill=fill)

    code = run_board.main(["--db", str(db_path), "--once", "--stale-after", "0"])

    captured = capsys.readouterr()
    assert code == 0
    assert "run_main" in captured.out
    assert "0:30" in captured.out


def test_cli_dispatches_run_board_with_the_parsed_flags(tmp_path, monkeypatch):
    captured: list[dict] = []

    def fake_run_run_board(**kwargs):
        captured.append(kwargs)
        return 0

    monkeypatch.setattr(run_board, "run_run_board", fake_run_run_board)
    explicit = str(tmp_path / "explicit.db")

    code = cli_module.main(
        ["run-board", "--db", explicit, "--refresh-interval", "2.5", "--once"]
    )

    assert code == 0
    assert captured == [
        {
            "db_path": explicit,
            "refresh_interval": 2.5,
            "stale_after": 120.0,
            "once": True,
        }
    ]


def test_cli_run_board_flags_default_to_the_recorded_values(monkeypatch):
    captured: list[dict] = []
    monkeypatch.setattr(
        run_board,
        "run_run_board",
        lambda **kwargs: (captured.append(kwargs), 0)[1],
    )

    code = cli_module.main(["run-board"])

    assert code == 0
    assert len(captured) == 1
    kwargs = captured[0]
    assert kwargs["refresh_interval"] == 1.0
    assert kwargs["stale_after"] == 120.0
    assert kwargs["once"] is False
    assert kwargs["db_path"] == str(resolve_db_path())


def test_cli_run_board_db_default_comes_from_the_resolver(tmp_path, monkeypatch):
    env_path = tmp_path / "from_env.db"
    monkeypatch.setenv("AGENTIC_DB_PATH", str(env_path))

    parser = cli_module.build_arg_parser()
    args = parser.parse_args(["run-board"])

    assert args.command == "run-board"
    assert args.db == str(env_path)
    assert args.refresh_interval == 1.0
    assert args.stale_after == 120.0
    assert args.once is False


def test_cli_rejects_a_non_positive_refresh_interval(monkeypatch):
    monkeypatch.setattr(
        run_board,
        "run_run_board",
        lambda **kwargs: pytest.fail("the board must not be entered"),
    )
    for bad in ("0", "-1"):
        with pytest.raises(SystemExit) as raised:
            cli_module.main(["run-board", "--refresh-interval", bad])
        assert raised.value.code == 2


def test_cli_accepts_a_zero_stale_after_threshold(monkeypatch):
    captured: list[dict] = []
    monkeypatch.setattr(
        run_board,
        "run_run_board",
        lambda **kwargs: (captured.append(kwargs), 0)[1],
    )

    assert cli_module.main(["run-board", "--stale-after", "0", "--once"]) == 0
    assert captured[0]["stale_after"] == 0.0


def test_cli_keeps_the_slash_command_surface_unchanged():
    assert cli_module.parse_command("/exit").kind == "exit"
    assert cli_module.parse_command("/run-board").kind == "agent"
    assert set(cli_module.__dict__) >= {
        "Cli",
        "CliResult",
        "Command",
        "CommandKind",
        "parse_command",
        "run_cli",
        "build_arg_parser",
        "main",
    }
    import cli

    assert set(cli.__all__) == {
        "Cli",
        "CliResult",
        "Command",
        "parse_command",
        "run_cli",
    }


def test_cli_module_import_has_no_parser_side_effects():
    parser = cli_module.build_arg_parser()
    assert parser.parse_args(["run-board"]).command == "run-board"
    assert cli_module.build_arg_parser() is not parser


# -- the interactive prompt_toolkit panel -------------------------------


def test_interactive_panel_quits_on_q_and_returns_zero(tmp_path):
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    def fill(connection):
        _insert_run(
            connection,
            run_id="run_panel",
            role="worker",
            task_id="task-010",
            attempt=1,
            status="running",
            started_at=_iso(_now()),
        )

    db_path = _build_registry(tmp_path, fill=fill)

    with create_pipe_input() as pipe:
        with create_app_session(input=pipe, output=DummyOutput()):
            pipe.send_text("\x1b[B")  # down: select the next row (there is one)
            pipe.send_text("q")
            assert run_run_board(db_path=str(db_path), refresh_interval=0.05) == 0


def test_interactive_panel_repaints_from_its_single_refresh_task(tmp_path, monkeypatch):
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    def fill(connection):
        _insert_run(
            connection,
            run_id="run_task",
            role="worker",
            task_id="task-010",
            attempt=1,
            status="running",
            started_at=_iso(_now()),
        )

    db_path = _build_registry(tmp_path, fill=fill)

    ticks: list[str | None] = []
    original_read = run_board._BoardDataSource.read

    def counting_read(self, selected_run_id=None):
        ticks.append(selected_run_id)
        return original_read(self, selected_run_id)

    monkeypatch.setattr(run_board._BoardDataSource, "read", counting_read)

    with create_pipe_input() as pipe:
        with create_app_session(input=pipe, output=DummyOutput()):

            def quit_soon() -> None:
                time.sleep(0.5)
                pipe.send_text("q")

            feeder = threading.Thread(target=quit_soon)
            feeder.start()
            try:
                code = run_run_board(db_path=str(db_path), refresh_interval=0.05)
            finally:
                feeder.join()

    assert code == 0
    assert len(ticks) >= 2, "the asyncio refresh task never re-read the registry"


# -- static source assertions -------------------------------------------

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


def _module_source() -> str:
    assert MODULE_PATH.is_file(), f"missing run board module: {MODULE_PATH}"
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


def test_module_contains_no_write_sql_keywords():
    assert _WRITE_KEYWORD_RE.findall(_module_source()) == []


def test_module_contains_no_llm_or_model_client_imports():
    source = _module_source()
    lowered = source.lower()
    for token in _MODEL_CLIENT_TOKENS:
        assert token not in lowered, f"module mentions a model client: {token}"
    assert "llm" not in lowered, "the run board must not mention an LLM at all"
    assert re.search(
        r"^\s*(?:import|from)\s+[\w.]*\bllm\b", source, re.MULTILINE
    ) is None
    imported = _imported_names(source)
    assert not {name for name in imported if "llm" in name.lower()}


def test_module_never_calls_sqlite3_connect_directly():
    source = _module_source()
    assert "sqlite3.connect" not in source
    assert re.search(r"sqlite3\s*\.\s*connect", source) is None
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            target = node.func
            name = getattr(target, "attr", None) or getattr(target, "id", None)
            assert name != "connect", "the run board must not open its own connection"


def test_module_imports_no_writable_store_and_no_run_store():
    imported = _imported_names(_module_source())
    assert not {name for name in imported if name.startswith("storage.run_store")}
    assert not {name for name in imported if "SqliteStore" in name}
    assert "storage.sqlite.resolve_db_path" in imported
    assert "ui.run_board_data" in imported


def test_module_uses_no_thread_no_watcher_and_no_blocking_poll():
    source = _module_source()
    imported = _imported_names(source)
    assert not {name for name in imported if name.split(".")[0] == "threading"}
    assert not {name for name in imported if "watchdog" in name}
    assert "threading" not in source
    assert "watchdog" not in source.lower()
    assert "inotify" not in source.lower()
    assert "time.sleep" not in source
    assert not {name for name in imported if name.split(".")[0] == "time"}
    assert "asyncio" in imported


def test_module_never_migrates_and_never_creates_directories():
    source = _module_source()
    assert "apply_pending_migrations" not in source
    assert "mkdir" not in source
    assert "docs/decisions/0002-run-board-ui.md" in source


def test_module_uses_the_data_layer_for_every_read():
    imported = _imported_names(_module_source())
    assert {
        "ui.run_board_data.list_board_runs",
        "ui.run_board_data.get_run_detail",
        "ui.run_board_data.get_role_counts",
        "ui.run_board_data.DEFAULT_REFRESH_INTERVAL_S",
        "ui.run_board_data.STALE_RUNNING_AFTER_S",
    } <= imported
    # No query text of its own: the panel owns no SQL statement.
    for statement in ("SELECT", "FROM", "WHERE", "ORDER BY"):
        assert statement not in _module_source()
