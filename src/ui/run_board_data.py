"""Read-only data layer for the run board.

The board is a strictly read-only observer of the run registry
(``docs/decisions/0002-run-board-ui.md``). This module owns the queries that a
refresh tick performs: the board list, one run's detail with its ordered
events, one run's events, per-role counts, and the stale-running predicate.

Read-only access (0002 section 2 reconciled with 0008)
-----------------------------------------------------
0002 section 2 fixes the recipe: a short-lived
``file:<path>?mode=ro`` connection opened with ``uri=True`` and
``timeout=0.1``, pinned with ``PRAGMA query_only = ON``. 0008 later made
``src/storage/connection.py`` the only module allowed to open a connection, and
its consequences name the run board's call site verbatim. Both decisions hold by
opening through :func:`storage.connection.connect_enforced` with
``read_only=True`` and :data:`_READ_ONLY_TIMEOUT_S`: that helper performs the
recorded recipe (``mode=ro`` URI, ``uri=True``, the 0.1 s lock timeout) and adds
only connection-local pragmas (``foreign_keys``, ``query_only``) — never a
journal-mode, synchronous, or temp-store pragma, and it never creates the file.
The connection is opened, read, and closed inside a single public call so the
board holds no handle and no read transaction between ticks.

Nothing on this path creates a directory, creates the database file, runs a
migration, or takes the read-write store class from ``storage.sqlite``: that
store's opener creates directories, opens the file for writing, and switches the
journal mode, all of which an observer must not do.

Degraded reads
--------------
A missing database file, a database without the registry tables, ``:memory:``
(a private database that can never hold the shared registry), and a busy or
locked database all surface as ``sqlite3.OperationalError`` from either the
opener or the query. Every public function therefore degrades to the empty
result (``[]`` or ``None``) instead of raising, which is what the board renders
as its empty state.

Staleness (0002 section 5)
--------------------------
0002 and 0001 place staleness in the shared helper
``find_stale_runs(threshold_seconds=int(...))`` in ``src/storage/run_store.py``,
but that helper and its pid-liveness probe are bound to a read-write store
instance, which this read path may not construct. The predicate is therefore
re-implemented here with identical semantics — the same ``int`` threshold
reconciliation, the same ``started_at`` basis, the same
``os.kill(pid, 0)`` liveness rule and foreign-host fallback — and pinned by
tests. ``src/storage/run_store.py`` is deliberately neither modified nor
imported, so the two definitions cannot be silently unified by an import that
would drag the read path back onto a writable connection.

No model calls of any kind are made here, no network I/O is performed, and no
rows are ever mutated: the board reports, the launcher closes.
"""

from __future__ import annotations

import datetime
import json
import os
import socket
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

from storage.connection import connect_enforced

#: Repaint period of the live board, in seconds (0002 section 3).
DEFAULT_REFRESH_INTERVAL_S = 1.0

#: Age in seconds after which a ``running`` row is a staleness candidate
#: (0002 section 5).
STALE_RUNNING_AFTER_S = 120.0

#: Lock timeout for a read-only connection: a tenth of a second, so a reader
#: never queues up behind or in front of a pipeline writer (0002 section 2).
_READ_ONLY_TIMEOUT_S = 0.1

#: The `int` threshold the shared helper in ``run_store`` takes (0002's
#: reconciliation table: ``threshold_seconds=int(STALE_RUNNING_AFTER_S)``).
_STALE_THRESHOLD_SECONDS = int(STALE_RUNNING_AFTER_S)

#: The only non-terminal value of the ``runs.status`` CHECK constraint.
_RUN_STATUS_RUNNING = "running"

#: Column list for the board projection: the fields the board renders plus the
#: two columns the staleness predicate needs.
_BOARD_RUN_COLUMNS_SQL = (
    "run_id, role, pipeline, task_id, status, attempt, "
    "started_at, ended_at, pid, host"
)

_RUN_DETAIL_COLUMNS_SQL = f"{_BOARD_RUN_COLUMNS_SQL}, prompt, output, error"

_EVENT_COLUMNS_SQL = "run_id, seq, ts, kind, payload_json"

_BOARD_RUNS_SQL = (
    f"SELECT {_BOARD_RUN_COLUMNS_SQL} FROM runs "
    "ORDER BY started_at DESC, run_id DESC;"
)

_RUN_ROW_SQL = f"SELECT {_RUN_DETAIL_COLUMNS_SQL} FROM runs WHERE run_id = ?;"

_RUN_EVENTS_SQL = (
    f"SELECT {_EVENT_COLUMNS_SQL} FROM run_events "
    "WHERE run_id = ? ORDER BY seq ASC;"
)

_ROLE_COUNT_ROWS_SQL = (
    "SELECT role, status, started_at, ended_at, pid, host FROM runs;"
)

_T = TypeVar("_T")


@dataclass(frozen=True)
class BoardRun:
    """Read-only projection of one run row for the board list.

    Requirement 3 names the task field ``task``; the shipped ``runs`` column is
    ``task_id``, and this projection keeps the column's own name.
    """

    run_id: str
    role: str | None
    pipeline: str | None
    task_id: str | None
    status: str
    attempt: int | None
    started_at: str | None
    ended_at: str | None
    elapsed_seconds: float | None
    is_stale: bool


@dataclass(frozen=True)
class RunEventRow:
    """Read-only projection of one run event row.

    The recorded signature names a ``created_at`` field; ``run_events`` has no
    such column — its timestamp column is ``ts`` (0001's amendment says the
    event table carries ``ts`` only) — so the field here is ``ts``.
    """

    seq: int
    kind: str
    payload: Mapping[str, Any]
    ts: str | None


@dataclass(frozen=True)
class RunDetail:
    """Read-only run detail including prompt, output, error and ordered events."""

    run: BoardRun
    prompt: str | None
    output: str | None
    error: str | None
    events: tuple[RunEventRow, ...]


@dataclass(frozen=True)
class RoleCount:
    """Per-role active, inactive and instance counts from the ``runs`` table.

    A ``running`` row the staleness predicate flags counts as inactive. The
    stored role value is bucketed verbatim, so a row with a NULL role yields its
    own bucket with ``role=None``.
    """

    role: str | None
    active: int
    inactive: int
    instances: int


# -- staleness (0002 section 5) -----------------------------------------


def classify_stale(
    status: str,
    started_at: str | None,
    last_activity_at: str | None,
    pid: int | None,
    *,
    now: datetime.datetime | None = None,
    host: str | None = None,
) -> bool:
    """Return whether one row is a stale ``running`` row.

    ``False`` for every status other than ``running``. The timestamp basis is
    ``last_activity_at`` when it is given and ``started_at`` otherwise: today's
    ``runs`` table has no heartbeat column, so callers pass ``None`` and
    ``started_at`` decides; the parameter is the seam a future heartbeat column
    would fill without changing this rule.

    The row is old when its basis precedes ``now`` by at least the threshold
    (string comparison on the UTC ISO-8601 millisecond format, which equals time
    ordering), and it is stale when it is old **and** its recorded pid is not
    provably alive. Liveness is ``os.kill(pid, 0)``: no exception means alive,
    ``ProcessLookupError`` means gone, ``PermissionError`` means alive (EPERM is
    proof of existence), and any other ``OSError`` leaves liveness undetermined.
    Liveness is undetermined when the pid is ``None`` or the recorded ``host``
    differs from this host; the timestamp rule then decides on its own. A
    missing or unparseable basis timestamp is never stale.
    """
    if status != _RUN_STATUS_RUNNING:
        return False
    basis = last_activity_at if last_activity_at is not None else started_at
    if basis is None or _parse_timestamp(basis) is None:
        return False

    reference = _now_utc() if now is None else _as_utc(now)
    cutoff = _format_utc(
        reference - datetime.timedelta(seconds=_STALE_THRESHOLD_SECONDS)
    )
    if basis >= cutoff:
        return False
    if _pid_is_alive(pid, host) is True:
        return False
    return True


# -- board queries ------------------------------------------------------


def list_board_runs(database_path: str | Path) -> list[BoardRun]:
    """Return one :class:`BoardRun` per ``runs`` row, newest first.

    Ordered by ``started_at`` descending with ``run_id`` descending as the
    tie-break, so a snapshot is deterministic. One ``now`` is read per call and
    used for every elapsed value and every stale flag in the snapshot.
    """
    now = _now_utc()

    def _read(connection: sqlite3.Connection) -> list[BoardRun]:
        rows = connection.execute(_BOARD_RUNS_SQL).fetchall()
        return [_board_run_from_row(row, now=now) for row in rows]

    return _with_read_only(database_path, _read, [])


def get_run_detail(run_id: str, database_path: str | Path) -> RunDetail | None:
    """Return one run with prompt, output, error and its ordered events.

    ``None`` when the run is unknown, the database is absent, or the read hits a
    busy or locked database.
    """
    now = _now_utc()

    def _read(connection: sqlite3.Connection) -> RunDetail | None:
        row = connection.execute(_RUN_ROW_SQL, (run_id,)).fetchone()
        if row is None:
            return None
        return RunDetail(
            run=_board_run_from_row(row, now=now),
            prompt=_optional_text(row["prompt"]),
            output=_optional_text(row["output"]),
            error=_optional_text(row["error"]),
            events=tuple(_event_rows(connection, run_id)),
        )

    return _with_read_only(database_path, _read, None)


def list_run_events(run_id: str, database_path: str | Path) -> list[RunEventRow]:
    """Return one run's events in ``seq`` ascending order.

    An unknown ``run_id``, a missing database, and a busy database all yield an
    empty list.
    """

    def _read(connection: sqlite3.Connection) -> list[RunEventRow]:
        return _event_rows(connection, run_id)

    return _with_read_only(database_path, _read, [])


def get_role_counts(database_path: str | Path) -> list[RoleCount]:
    """Return per-role active, inactive and instance counts, by role ascending.

    The aggregation runs in Python over one read-only snapshot because a
    ``running`` row the staleness predicate flags must count as inactive; one
    ``now`` is read per call. A NULL role is its own bucket, sorted last.
    """
    now = _now_utc()

    def _read(connection: sqlite3.Connection) -> list[RoleCount]:
        rows = connection.execute(_ROLE_COUNT_ROWS_SQL).fetchall()
        active: dict[str | None, int] = {}
        inactive: dict[str | None, int] = {}
        instances: dict[str | None, int] = {}
        for row in rows:
            role = _optional_text(row["role"])
            status = str(row["status"])
            pid = None if row["pid"] is None else int(row["pid"])
            stale = classify_stale(
                status,
                _optional_text(row["started_at"]),
                None,
                pid,
                now=now,
                host=_optional_text(row["host"]),
            )
            is_active = status == _RUN_STATUS_RUNNING and not stale
            active[role] = active.get(role, 0) + (1 if is_active else 0)
            inactive[role] = inactive.get(role, 0) + (0 if is_active else 1)
            instances[role] = instances.get(role, 0) + 1
        return [
            RoleCount(
                role=role,
                active=active[role],
                inactive=inactive[role],
                instances=instances[role],
            )
            for role in sorted(
                instances, key=lambda value: (value is None, value or "")
            )
        ]

    return _with_read_only(database_path, _read, [])


# -- read-only connection handling --------------------------------------


def _open_read_only(database_path: str | Path) -> sqlite3.Connection:
    """Open one short-lived read-only connection per the 0002/0008 recipe."""
    return connect_enforced(
        database_path, read_only=True, timeout=_READ_ONLY_TIMEOUT_S
    )


def _with_read_only(
    database_path: str | Path,
    query: Callable[[sqlite3.Connection], _T],
    default: _T,
) -> _T:
    """Run ``query`` against a read-only connection, degrading to ``default``.

    A missing database file, missing registry tables, ``:memory:``, and a busy
    or locked database all raise ``sqlite3.OperationalError`` — from the opener
    or from the query — and all degrade to the empty result. The connection is
    always closed, so no handle outlives the call.
    """
    try:
        connection = _open_read_only(database_path)
    except sqlite3.OperationalError:
        return default
    try:
        return query(connection)
    except sqlite3.OperationalError:
        return default
    finally:
        connection.close()


# -- row projections ----------------------------------------------------


def _board_run_from_row(row: sqlite3.Row, *, now: datetime.datetime) -> BoardRun:
    """Build one :class:`BoardRun` from a selected ``runs`` row."""
    status = str(row["status"])
    started_at = _optional_text(row["started_at"])
    ended_at = _optional_text(row["ended_at"])
    pid = None if row["pid"] is None else int(row["pid"])
    host = _optional_text(row["host"])
    return BoardRun(
        run_id=str(row["run_id"]),
        role=_optional_text(row["role"]),
        pipeline=_optional_text(row["pipeline"]),
        task_id=_optional_text(row["task_id"]),
        status=status,
        attempt=None if row["attempt"] is None else int(row["attempt"]),
        started_at=started_at,
        ended_at=ended_at,
        elapsed_seconds=_elapsed_seconds(status, started_at, ended_at, now),
        is_stale=classify_stale(
            status, started_at, None, pid, now=now, host=host
        ),
    )


def _event_rows(connection: sqlite3.Connection, run_id: str) -> list[RunEventRow]:
    """Return one run's events in ``seq`` ascending order."""
    rows = connection.execute(_RUN_EVENTS_SQL, (run_id,)).fetchall()
    return [
        RunEventRow(
            seq=int(row["seq"]),
            kind=str(row["kind"]),
            payload=_decode_payload(_optional_text(row["payload_json"])),
            ts=_optional_text(row["ts"]),
        )
        for row in rows
    ]


def _decode_payload(text: str | None) -> Mapping[str, Any]:
    """Decode ``run_events.payload_json`` into a mapping, tolerating damage.

    A payload column that is not valid JSON text (a truncated row) or that
    decodes to a non-mapping value degrades instead of raising: an undecodable
    payload becomes an empty mapping, and any other decoded value is carried
    under a single ``value`` key.
    """
    if not text:
        return {}
    try:
        decoded = json.loads(text)
    except ValueError:
        return {}
    if isinstance(decoded, Mapping):
        return decoded
    return {"value": decoded}


# -- time helpers -------------------------------------------------------


def _now_utc() -> datetime.datetime:
    """Return the current UTC instant; one read per public call."""
    return datetime.datetime.now(datetime.timezone.utc)


def _as_utc(value: datetime.datetime) -> datetime.datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=datetime.timezone.utc)
    return value.astimezone(datetime.timezone.utc)


def _format_utc(value: datetime.datetime) -> str:
    """Format an instant as UTC ISO-8601 with millisecond precision."""
    return _as_utc(value).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _parse_timestamp(value: str | None) -> datetime.datetime | None:
    """Parse a stored UTC ISO-8601 timestamp; ``None`` when absent or damaged."""
    if not value:
        return None
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    return _as_utc(parsed)


def _elapsed_seconds(
    status: str,
    started_at: str | None,
    ended_at: str | None,
    now: datetime.datetime,
) -> float | None:
    """Return a run's elapsed seconds per 0002 section 4, or ``None``.

    An active run is measured to ``now``, so the value is recomputed on every
    call and never stored. A finished run is measured from ``started_at`` to
    ``ended_at``; a terminal row whose ``ended_at`` is missing is a contract
    violation, so the duration stays unknown rather than being invented from
    ``now``. A missing or unparseable ``started_at`` yields ``None``, and a
    negative difference (clock skew) is clamped to zero.
    """
    started = _parse_timestamp(started_at)
    if started is None:
        return None
    if status == _RUN_STATUS_RUNNING:
        finished = now
    else:
        finished = _parse_timestamp(ended_at)
        if finished is None:
            return None
    return max(0.0, (finished - started).total_seconds())


# -- small value helpers ------------------------------------------------


def _optional_text(value: Any) -> str | None:
    """Return ``None`` for a NULL column, otherwise its text value."""
    return None if value is None else str(value)


def _pid_is_alive(pid: int | None, host: str | None) -> bool | None:
    """Probe ``os.kill(pid, 0)``; ``None`` means liveness is undetermined.

    Undetermined when there is no pid or the row was written on another host.
    ``PermissionError`` means the process exists (EPERM), so it is alive.
    """
    if pid is None:
        return None
    if host is not None and host != socket.gethostname():
        return None
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None
    return True
