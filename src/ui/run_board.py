"""Run board panel: board rendering, detail pane, per-role counts, live refresh.

The panel implements the delivery decision recorded in
``docs/decisions/0002-run-board-ui.md``:

* **section 1 (delivery and entrypoint wiring).** A ``prompt_toolkit`` panel
  hosted inside the existing CLI process, reachable as the ``run-board``
  subcommand of :mod:`cli.cli`, with the four flags ``--db``,
  ``--refresh-interval``, ``--stale-after`` and ``--once``, and the entrypoint
  ``run_run_board(db_path=None, refresh_interval=1.0, stale_after=120.0,
  once=False) -> int``. A missing database renders the empty state and exits
  ``0``; ``:memory:`` is treated exactly like a missing database and is
  short-circuited before any data-layer call; a non-positive refresh interval is
  a usage error (exit ``2``); an operator quit (``q`` or ``Ctrl-C``) exits ``0``.
* **section 3 (live refresh).** One in-process ``asyncio`` /
  ``prompt_toolkit`` timer. The panel's ``pre_run`` starts a single background
  task that sleeps ``refresh_interval`` (default
  ``run_board_data.DEFAULT_REFRESH_INTERVAL_S`` = 1.0 s), performs one read
  tick, invalidates the screen, and repeats until the operator quits. Each tick
  captures **one** snapshot object (board rows, the selected run's detail and
  the per-role counts) and repaints from that snapshot, so a repaint never mixes
  two reads. A read that raises ``sqlite3.Error`` keeps the last successfully
  rendered snapshot on screen and retries on the next tick; a traceback is never
  printed and the loop never exits.
* **section 4 (elapsed time).** The duration is *derived* by the data layer and
  only formatted here: ``h:mm:ss`` when the duration is at least one hour (hours
  are not zero-padded and are not wrapped at 24) and ``m:ss`` otherwise, never
  with sub-second precision, and an em dash when the duration is unknown. The
  panel never recomputes a duration from timestamps.

Read-only by construction
-------------------------
Every read goes through :mod:`ui.run_board_data`. This module opens no database
connection of its own (``sqlite3`` is imported for its exception type only), owns
no query text, takes no transaction, runs no migration, and creates no file and
no directory: a mistyped ``--db`` renders the empty state and the path stays
absent. It also makes no model calls of any kind and performs no network I/O:
the board is a deterministic renderer over rows a launcher already wrote.

Known limitations (recorded, not worked around here)
----------------------------------------------------
* ``BoardRun`` carries no ``pid`` and no ``host``, so the panel cannot tell
  "stale, pid provably dead" from 0002 section 5's ``stale (pid unknown)``
  label. The stale marker is rendered from ``BoardRun.is_stale`` and the
  pid-unknown wording is deliberately not fabricated.
* The staleness threshold is owned by ``ui.run_board_data.STALE_RUNNING_AFTER_S``
  (0002 section 5). ``--stale-after`` / ``stale_after`` is accepted, validated
  as a float and echoed in the snapshot header, but a custom value cannot change
  a row's stale flag without a change to the data layer.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import json
import math
import sqlite3  # exception type only: this module never opens a connection
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ui.run_board_data import (
    DEFAULT_REFRESH_INTERVAL_S,
    STALE_RUNNING_AFTER_S,
    get_role_counts,
    get_run_detail,
    list_board_runs,
)

#: The degenerate database path the board refuses to open (0002 section 1).
_MEMORY_DATABASE = ":memory:"

#: Empty-state line shared by the board and the role-count tables.
_EMPTY_STATE_MESSAGE = "no runs recorded"

#: Cell value for an unknown duration or a missing field (em dash).
_UNKNOWN_CELL = "\u2014"

#: Placeholder for an absent prompt, output, error or payload.
_MISSING_TEXT = "(none)"

#: Marker rendered in the stale column of a stale ``running`` row.
_STALE_MARKER = "stale"

#: Rendered when there is no events tuple, or no selected run.
_NO_EVENTS_MESSAGE = "(no events)"
_NO_DETAIL_MESSAGE = "no run selected"

#: Board columns (0002 section 1 / 0001 role-pipeline rendering).
_BOARD_HEADERS = (
    "RUN ID",
    "ROLE/PIPELINE",
    "TASK",
    "STATUS",
    "ELAPSED",
    "ATTEMPT",
    "STALE",
)

#: Per-role count columns.
_COUNT_HEADERS = ("ROLE", "ACTIVE", "INACTIVE", "INSTANCES")

#: Longest payload summary rendered on one timeline line.
_MAX_PAYLOAD_SUMMARY = 120

#: Column separator of the plain-text tables.
_COLUMN_SEPARATOR = "  "


# -- small field-access helpers -----------------------------------------

# The renderers accept both the frozen dataclasses of ``ui.run_board_data``
# (attribute access) and plain mappings (key access), so one helper serves both
# shapes without the renderers caring which one they were handed.


def _field(value: Any, name: str, default: Any = None) -> Any:
    """Return ``name`` from a mapping or from an object's attributes."""
    if isinstance(value, Mapping):
        return value.get(name, default)
    return getattr(value, name, default)


def _first_field(value: Any, names: Sequence[str], default: Any = None) -> Any:
    """Return the first present field among ``names`` (``task_id`` / ``task``)."""
    for name in names:
        found = _field(value, name)
        if found is not None:
            return found
    return default


def _rows(values: Any) -> list[Any]:
    """Coerce a sequence of rows into a list, tolerating ``None``."""
    if values is None:
        return []
    if isinstance(values, Mapping):
        return [values]
    if isinstance(values, (str, bytes)):
        return []
    return list(values)


def _optional_text(value: Any) -> str | None:
    """Return ``None`` for an absent value, otherwise its text."""
    return None if value is None else str(value)


def _cell(value: Any, *, missing: str = _UNKNOWN_CELL) -> str:
    """Return one table cell, using ``missing`` for an absent value."""
    text = _optional_text(value)
    if text is None or text == "":
        return missing
    return text


# -- 0002 section 4: elapsed formatting ---------------------------------


def _format_elapsed(seconds: Any) -> str:
    """Format an elapsed duration per 0002 section 4.

    ``h:mm:ss`` when the duration is at least one hour (hours are not
    zero-padded and are not wrapped at 24), ``m:ss`` otherwise, and an em dash
    when the duration is unknown. Sub-second precision is never shown, and a
    negative duration (clock skew) is clamped to zero. The value itself is
    always the one the data layer computed; the panel never recomputes it.
    """
    if seconds is None:
        return _UNKNOWN_CELL
    try:
        total = float(seconds)
    except (TypeError, ValueError):
        return _UNKNOWN_CELL
    if math.isnan(total) or math.isinf(total):
        return _UNKNOWN_CELL
    whole = int(max(0.0, total))
    hours, remainder = divmod(whole, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


# -- plain-text tables --------------------------------------------------


def _format_table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    """Render one aligned plain-text table, without trailing whitespace."""
    table = [list(headers)] + [list(row) for row in rows]
    widths = [0] * len(headers)
    for row in table:
        for index, cell in enumerate(row):
            if index < len(widths):
                widths[index] = max(widths[index], len(cell))
    lines: list[str] = []
    for position, row in enumerate(table):
        padded = [
            cell.ljust(widths[index]) for index, cell in enumerate(row)
        ]
        lines.append(_COLUMN_SEPARATOR.join(padded).rstrip())
        if position == 0:
            lines.append(
                _COLUMN_SEPARATOR.join("-" * width for width in widths).rstrip()
            )
    return lines


# -- the board ----------------------------------------------------------


def _role_label(run: Any) -> str:
    """Render ``pipeline/role`` per 0001, or ``role`` when no pipeline is set."""
    role = _cell(_field(run, "role"))
    pipeline = _optional_text(_field(run, "pipeline"))
    if pipeline is None or pipeline == "":
        return role
    return f"{pipeline}/{role}"


def _board_cells(run: Any) -> tuple[str, ...]:
    """Return the board-table cells for one run row."""
    stale = _STALE_MARKER if _field(run, "is_stale") else ""
    return (
        _cell(_field(run, "run_id")),
        _role_label(run),
        _cell(_first_field(run, ("task_id", "task"))),
        _cell(_field(run, "status")),
        _format_elapsed(_field(run, "elapsed_seconds")),
        _cell(_field(run, "attempt")),
        stale,
    )


def render_run_board(runs: Sequence[Mapping[str, Any]] | None) -> str:
    """Render the board table: one line per run, newest first.

    Columns: the run id, the 0001 ``pipeline/role`` label, the task, the stored
    status, the elapsed duration (formatted per 0002 section 4 from the value
    the data layer computed), the attempt, and the stale marker. An empty or
    absent board renders the header plus the empty-state line.
    """
    rows = [_board_cells(run) for run in _rows(runs)]
    lines = _format_table(_BOARD_HEADERS, rows)
    if not rows:
        lines.append(_EMPTY_STATE_MESSAGE)
    return "\n".join(lines)


# -- the detail pane ----------------------------------------------------


def _labelled_block(label: str, value: str | None) -> list[str]:
    """Render one indented, multi-line text block with a ``(none)`` placeholder."""
    lines = [f"{label}:"]
    if value is None or value == "":
        lines.append(f"  {_MISSING_TEXT}")
        return lines
    for line in value.splitlines():
        lines.append(f"  {line}")
    return lines


def _summarise_payload(payload: Any) -> str:
    """Render a payload mapping as one compact, length-bounded line."""
    if payload is None:
        return _MISSING_TEXT
    if isinstance(payload, Mapping):
        try:
            text = json.dumps(
                dict(payload),
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            )
        except (TypeError, ValueError):
            text = str(payload)
    else:
        text = str(payload)
    text = " ".join(text.split())
    if len(text) > _MAX_PAYLOAD_SUMMARY:
        text = text[: _MAX_PAYLOAD_SUMMARY - 1] + "\u2026"
    return text


def _sorted_events(events: Any) -> list[Any]:
    """Return the event rows ordered by ``seq`` ascending, tolerant of damage."""
    if events is None or isinstance(events, (Mapping, str, bytes)):
        return []
    try:
        items = list(events)
    except TypeError:
        return []

    def _key(event: Any) -> int:
        seq = _field(event, "seq")
        try:
            return int(seq)
        except (TypeError, ValueError):
            return sys.maxsize

    return sorted(items, key=_key)


def _event_line(event: Any) -> str:
    """Render one tool-call timeline line: seq, ts, kind and a payload summary."""
    seq = _cell(_field(event, "seq"))
    ts = _cell(_field(event, "ts"))
    kind = _cell(_field(event, "kind"))
    payload = _summarise_payload(_field(event, "payload"))
    return _COLUMN_SEPARATOR.join((seq.rjust(3), ts, kind, payload))


def _detail_header_lines(run: Any) -> list[str]:
    """Render the labelled field lines of the selected run."""
    lines = [f"Run: {_cell(_field(run, 'run_id'))}"]
    lines.append(f"Role/Pipeline: {_role_label(run)}")
    lines.append(f"Task: {_cell(_first_field(run, ('task_id', 'task')))}")
    lines.append(f"Status: {_cell(_field(run, 'status'))}")
    lines.append(f"Elapsed: {_format_elapsed(_field(run, 'elapsed_seconds'))}")
    lines.append(f"Attempt: {_cell(_field(run, 'attempt'))}")
    lines.append(f"Started: {_cell(_field(run, 'started_at'))}")
    lines.append(f"Ended: {_cell(_field(run, 'ended_at'))}")
    lines.append(f"Stale: {_STALE_MARKER if _field(run, 'is_stale') else 'no'}")
    return lines


def render_run_detail(detail: Mapping[str, Any] | None) -> str:
    """Render the selected run's detail pane.

    The pane shows the run's field summary, its prompt, output and error (each
    tolerant of an absent value), and the run's events ordered by ``seq`` as a
    tool-call timeline whose every line carries the sequence number, the
    timestamp, the event kind and a compact one-line summary of the payload
    mapping. ``None`` renders the "no run selected" state, and a run with no
    events renders an explicit empty timeline rather than failing.
    """
    if detail is None:
        return _NO_DETAIL_MESSAGE

    run = _field(detail, "run")
    lines: list[str] = []
    if run is None:
        lines.append(f"Run: {_UNKNOWN_CELL}")
    else:
        lines.extend(_detail_header_lines(run))
    lines.append("")
    lines.extend(_labelled_block("Prompt", _optional_text(_field(detail, "prompt"))))
    lines.append("")
    lines.extend(_labelled_block("Output", _optional_text(_field(detail, "output"))))
    lines.append("")
    lines.extend(_labelled_block("Error", _optional_text(_field(detail, "error"))))
    lines.append("")
    lines.append("Timeline:")
    events = _sorted_events(_field(detail, "events"))
    if not events:
        lines.append(f"  {_NO_EVENTS_MESSAGE}")
    for event in events:
        lines.append(f"  {_event_line(event)}")
    return "\n".join(lines)


# -- per-role counts ----------------------------------------------------


def render_role_counts(counts: Sequence[Mapping[str, Any]] | None) -> str:
    """Render the per-role active / inactive / instance count table.

    Active and inactive come from the data layer, where a stale ``running`` row
    already counts as inactive; the panel only formats them.
    """
    rows: list[tuple[str, ...]] = []
    for count in _rows(counts):
        rows.append(
            (
                _cell(_field(count, "role")),
                _cell(_field(count, "active")),
                _cell(_field(count, "inactive")),
                _cell(_field(count, "instances")),
            )
        )
    lines = _format_table(_COUNT_HEADERS, rows)
    if not rows:
        lines.append(_EMPTY_STATE_MESSAGE)
    return "\n".join(lines)


# -- snapshots ----------------------------------------------------------


def _now_iso() -> str:
    """Return the snapshot instant as a UTC ISO-8601 millisecond string."""
    moment = datetime.datetime.now(datetime.timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


@dataclass(frozen=True)
class _Snapshot:
    """One tick's worth of board state, captured once and rendered from twice."""

    database_path: str = ""
    captured_at: str = ""
    runs: tuple[Any, ...] = ()
    detail: Any | None = None
    role_counts: tuple[Any, ...] = ()
    selected_run_id: str | None = None
    stale_after: float = STALE_RUNNING_AFTER_S
    notice: str | None = None


def _empty_notice(database_path: str, runs: Sequence[Any]) -> str | None:
    """Return the non-fatal message shown above an empty board, if any."""
    if runs:
        return None
    try:
        exists = Path(database_path).exists()
    except OSError:
        exists = False
    if not exists:
        return f"database not found: {database_path} (showing the empty board)"
    return None


def _empty_snapshot(database_path: str, *, notice: str | None = None) -> _Snapshot:
    """Return the empty-state snapshot for a path the board will not read."""
    return _Snapshot(
        database_path=database_path,
        captured_at=_now_iso(),
        notice=notice,
    )


def _render_snapshot(snapshot: _Snapshot) -> str:
    """Render one whole snapshot as plain text: header, board, counts, detail."""
    header = (
        f"run board  db={snapshot.database_path or _UNKNOWN_CELL}  "
        f"snapshot={snapshot.captured_at}  stale-after={snapshot.stale_after:g}s"
    )
    parts = [header]
    if snapshot.notice:
        parts.append(snapshot.notice)
    parts.append(render_run_board(snapshot.runs))
    parts.append(render_role_counts(snapshot.role_counts))
    if snapshot.runs:
        parts.append(render_run_detail(snapshot.detail))
    return "\n\n".join(parts)


def _row_ids(snapshot: _Snapshot | None) -> list[str]:
    """Return the snapshot's run ids, newest first, tolerating missing ids."""
    if snapshot is None:
        return []
    ids: list[str] = []
    for run in snapshot.runs:
        run_id = _optional_text(_field(run, "run_id"))
        if run_id is not None and run_id not in ids:
            ids.append(run_id)
    return ids


class _BoardDataSource:
    """One tick over :mod:`ui.run_board_data`; each tick opens and closes its own reads."""

    def __init__(
        self,
        database_path: str,
        stale_after: float = STALE_RUNNING_AFTER_S,
    ) -> None:
        self.database_path = str(database_path)
        self.stale_after = float(stale_after)

    def read(self, selected_run_id: str | None = None) -> _Snapshot:
        """Read one snapshot: board rows, the selected run's detail, role counts.

        The selection is kept stable by ``run_id`` across ticks: it survives
        while that run is still on the board and clamps to the first (newest)
        row when it disappears. No connection outlives this call - the data
        layer opens, reads and closes a short-lived read-only handle per query.
        """
        runs = list(list_board_runs(self.database_path))
        run_ids = [
            run_id
            for run_id in (_optional_text(_field(run, "run_id")) for run in runs)
            if run_id is not None
        ]
        if selected_run_id is not None and selected_run_id in run_ids:
            selection: str | None = selected_run_id
        elif run_ids:
            selection = run_ids[0]
        else:
            selection = None
        detail = (
            get_run_detail(selection, self.database_path)
            if selection is not None
            else None
        )
        counts = list(get_role_counts(self.database_path))
        return _Snapshot(
            database_path=self.database_path,
            captured_at=_now_iso(),
            runs=tuple(runs),
            detail=detail,
            role_counts=tuple(counts),
            selected_run_id=selection,
            stale_after=self.stale_after,
            notice=_empty_notice(self.database_path, runs),
        )


def _coerce_snapshot(value: Any) -> _Snapshot:
    """Coerce a data source's return value into a :class:`_Snapshot`."""
    if isinstance(value, _Snapshot):
        return value
    runs = _rows(_field(value, "runs"))
    counts = _rows(_field(value, "role_counts"))
    selected = _optional_text(_field(value, "selected_run_id"))
    if selected is None and runs:
        selected = _optional_text(_field(runs[0], "run_id"))
    return _Snapshot(
        database_path=_optional_text(_field(value, "database_path")) or "",
        captured_at=_optional_text(_field(value, "captured_at")) or _now_iso(),
        runs=tuple(runs),
        detail=_field(value, "detail"),
        role_counts=tuple(counts),
        selected_run_id=selected,
        notice=_optional_text(_field(value, "notice")),
    )


class _CallableDataSource:
    """Adapt a plain ``read(selected_run_id)`` callable into a data source."""

    def __init__(self, reader: Callable[[str | None], Any]) -> None:
        self._reader = reader
        self.database_path = ""

    def read(self, selected_run_id: str | None = None) -> _Snapshot:
        return _coerce_snapshot(self._reader(selected_run_id))


def _coerce_source(data_source: Any) -> Any:
    """Return an object with a ``read(selected_run_id)`` method."""
    if data_source is None:
        return _BoardDataSource(_resolve_database_path(None))
    if isinstance(data_source, (str, Path)):
        return _BoardDataSource(str(data_source))
    if hasattr(data_source, "read"):
        return data_source
    if callable(data_source):
        return _CallableDataSource(data_source)
    raise TypeError("data_source must be a path, a callable, or expose read()")


class _BoardState:
    """Selection plus the last successfully rendered snapshot."""

    def __init__(self) -> None:
        self.snapshot: _Snapshot | None = None
        self.selected_run_id: str | None = None
        self.last_error: str | None = None

    def tick(self, source: Any) -> _Snapshot:
        """Perform one read tick, keeping the previous snapshot on a read error.

        A read that raises ``sqlite3.Error`` (busy, locked, transiently
        unreadable) never ends the board: the last successfully rendered
        snapshot stays on screen and the next tick retries. With no previous
        snapshot the empty state is rendered instead.
        """
        try:
            snapshot = _coerce_snapshot(source.read(self.selected_run_id))
        except sqlite3.Error as error:
            self.last_error = str(error)
            return self._current(source)
        self.last_error = None
        self.snapshot = snapshot
        self.selected_run_id = snapshot.selected_run_id
        return snapshot

    def _current(self, source: Any) -> _Snapshot:
        if self.snapshot is not None:
            return self.snapshot
        path = _optional_text(getattr(source, "database_path", "")) or ""
        notice = (
            f"read failed ({self.last_error}); showing the empty board"
            if self.last_error
            else None
        )
        return _empty_snapshot(path, notice=notice)

    def move(self, source: Any, delta: int) -> _Snapshot:
        """Move the selection by ``delta`` rows and re-read the detail pane."""
        ids = _row_ids(self.snapshot)
        if not ids:
            return self._current(source)
        current = (
            ids.index(self.selected_run_id)
            if self.selected_run_id in ids
            else 0
        )
        target = ids[max(0, min(len(ids) - 1, current + delta))]
        if target == self.selected_run_id:
            return self.snapshot if self.snapshot is not None else self._current(source)
        self.selected_run_id = target
        return self.tick(source)


# -- the 0002 section 3 refresh loop ------------------------------------


def _validated_interval(value: Any) -> float:
    """Return ``value`` as a positive number of seconds, or raise ``ValueError``.

    A non-positive interval is a usage error (0002 section 1), never a clamp and
    never a busy loop.
    """
    try:
        interval = float(value)
    except (TypeError, ValueError):
        raise ValueError("refresh interval must be a positive number of seconds") from None
    if math.isnan(interval) or math.isinf(interval) or interval <= 0.0:
        raise ValueError("refresh interval must be a positive number of seconds")
    return interval


def run_board_loop(
    data_source: Any | None = None,
    *,
    refresh_interval: float | None = None,
    iterations: int | None = None,
    output: Callable[[str], None] = print,
) -> None:
    """Run the refresh loop outside the panel, emitting one snapshot per tick.

    Each tick reads one snapshot, renders it from that snapshot alone, and hands
    the text to ``output``. ``iterations`` bounds the number of ticks (``None``
    loops until interrupted); between ticks the loop awaits
    ``asyncio.sleep(refresh_interval)``, so no thread, no separate process and
    no blocking poll are involved. ``data_source`` defaults to the registry path
    ``storage.sqlite.resolve_db_path()`` resolves to, and may be a path, an
    object exposing ``read(selected_run_id)``, or a callable with that signature.

    The selection is kept stable by ``run_id`` across ticks, so a run that is
    merely still present stays selected while new rows appear above it; when the
    selected run disappears the selection clamps to the first (newest) row.
    """
    interval = _validated_interval(
        DEFAULT_REFRESH_INTERVAL_S if refresh_interval is None else refresh_interval
    )
    source = _coerce_source(data_source)
    state = _BoardState()
    try:
        asyncio.run(_run_refresh_loop(source, state, interval, iterations, output))
    except KeyboardInterrupt:  # pragma: no cover - an operator interrupt is a clean quit
        pass


async def _run_refresh_loop(
    source: Any,
    state: _BoardState,
    interval: float,
    iterations: int | None,
    output: Callable[[str], None],
) -> None:
    """Await ``interval``, read one tick, emit the snapshot, repeat."""
    emitted = 0
    while iterations is None or emitted < iterations:
        if emitted:
            await asyncio.sleep(interval)
        output(_render_snapshot(state.tick(source)))
        emitted += 1


# -- the interactive prompt_toolkit panel -------------------------------


def _run_interactive(source: Any, state: _BoardState, refresh_interval: float) -> int:
    """Run the interactive panel until the operator quits with ``q`` or Ctrl-C."""
    from prompt_toolkit import Application
    from prompt_toolkit.application.current import get_app
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.layout import (
        Dimension,
        FormattedTextControl,
        HSplit,
        Layout,
        Window,
    )

    def header_text() -> str:
        snapshot = state.snapshot
        if snapshot is None:
            path = _optional_text(getattr(source, "database_path", "")) or _UNKNOWN_CELL
            captured_at = _UNKNOWN_CELL
        else:
            path = snapshot.database_path or _UNKNOWN_CELL
            captured_at = snapshot.captured_at
        return (
            f"run board  db={path}  snapshot={captured_at}  "
            f"refresh={refresh_interval:g}s  "
            f"selected={state.selected_run_id or _UNKNOWN_CELL}  "
            "up/down: select   q: quit"
        )

    def board_text() -> str:
        return render_run_board(state.snapshot.runs if state.snapshot else ())

    def counts_text() -> str:
        return render_role_counts(state.snapshot.role_counts if state.snapshot else ())

    def detail_text() -> str:
        return render_run_detail(state.snapshot.detail if state.snapshot else None)

    bindings = KeyBindings()

    @bindings.add("q")
    @bindings.add("c-c")
    def _quit(event: Any) -> None:
        event.app.exit(result=None)

    def _move(event: Any, delta: int) -> None:
        state.move(source, delta)
        event.app.invalidate()

    @bindings.add("up")
    @bindings.add("k")
    def _select_previous(event: Any) -> None:
        _move(event, -1)

    @bindings.add("down")
    @bindings.add("j")
    def _select_next(event: Any) -> None:
        _move(event, 1)

    layout = Layout(
        HSplit(
            [
                Window(
                    FormattedTextControl(header_text),
                    height=1,
                    always_hide_cursor=True,
                ),
                Window(
                    FormattedTextControl(board_text),
                    height=Dimension(min=2),
                    wrap_lines=False,
                    always_hide_cursor=True,
                ),
                Window(
                    FormattedTextControl(counts_text),
                    height=Dimension(min=2, max=10),
                    wrap_lines=False,
                    always_hide_cursor=True,
                ),
                Window(
                    FormattedTextControl(detail_text),
                    wrap_lines=False,
                    always_hide_cursor=True,
                ),
            ]
        )
    )

    app_ref: dict[str, Any] = {}

    async def _refresh_task() -> None:
        """Sleep one interval, read one tick, repaint; repeat until quit."""
        while True:
            await asyncio.sleep(refresh_interval)
            state.tick(source)
            app = app_ref.get("app")
            if app is not None:
                app.invalidate()

    def pre_run() -> None:
        """Start the single asyncio refresh task on the panel's own event loop."""
        app = get_app()
        app_ref["app"] = app
        app.create_background_task(_refresh_task())

    app = Application(
        layout=layout,
        key_bindings=bindings,
        full_screen=True,
    )
    app.run(pre_run=pre_run)
    return 0


# -- entrypoints --------------------------------------------------------


def _resolve_database_path(db_path: Any | None = None) -> str:
    """Resolve the registry path through the shared resolver (0002 section 1).

    ``storage.sqlite.resolve_db_path`` is the path resolver, not the writable
    store, and the board must never disagree with the writers about which file
    is the registry.
    """
    from storage.sqlite import resolve_db_path

    return str(resolve_db_path(db_path))


def run_run_board(
    db_path: Any | None = None,
    refresh_interval: float = DEFAULT_REFRESH_INTERVAL_S,
    stale_after: float = STALE_RUNNING_AFTER_S,
    once: bool = False,
) -> int:
    """Entrypoint recorded by 0002 section 1: show the run board and return an exit code.

    ``db_path`` is resolved through ``storage.sqlite.resolve_db_path`` and is
    never created. A missing database, a database without the registry tables
    and ``:memory:`` all render the empty state and return ``0``; ``:memory:`` is
    short-circuited before any data-layer call. ``once=True`` renders exactly one
    snapshot as plain text and returns ``0``. A non-positive
    ``refresh_interval`` is a usage error: a short message goes to stderr and
    ``2`` is returned without entering any loop. An interactive session returns
    ``0`` when the operator quits with ``q`` or Ctrl-C.
    """
    try:
        interval = _validated_interval(refresh_interval)
    except ValueError:
        print(
            "run-board: --refresh-interval must be a positive number of seconds "
            f"(got {refresh_interval!r})",
            file=sys.stderr,
        )
        return 2

    database_path = _resolve_database_path(db_path)
    if database_path == _MEMORY_DATABASE:
        print(
            _render_snapshot(
                _empty_snapshot(
                    database_path,
                    notice=(
                        ":memory: is a private database and cannot hold the shared "
                        "registry (showing the empty board)"
                    ),
                )
            )
        )
        return 0

    source = _BoardDataSource(database_path, stale_after)
    state = _BoardState()
    state.tick(source)

    if once:
        print(_render_snapshot(state.snapshot or _empty_snapshot(database_path)))
        return 0

    try:
        return _run_interactive(source, state, interval)
    except KeyboardInterrupt:
        return 0


def _positive_seconds(text: str) -> float:
    """argparse type for ``--refresh-interval``: a positive number of seconds."""
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"invalid number of seconds: {text!r}"
        ) from None
    if math.isnan(value) or math.isinf(value) or value <= 0.0:
        raise argparse.ArgumentTypeError(
            f"must be a positive number of seconds: {text!r}"
        )
    return value


def _build_arg_parser() -> argparse.ArgumentParser:
    """Build the board's own parser: the same four flags as the CLI subcommand."""
    parser = argparse.ArgumentParser(
        prog="run_board",
        description="Read-only run board over the agentic run registry.",
    )
    parser.add_argument(
        "--db",
        default=None,
        metavar="PATH",
        help="registry database to observe (default: the resolver's registry path)",
    )
    parser.add_argument(
        "--refresh-interval",
        type=_positive_seconds,
        default=DEFAULT_REFRESH_INTERVAL_S,
        metavar="SECONDS",
        help=(
            "repaint period in seconds, must be positive "
            f"(default: {DEFAULT_REFRESH_INTERVAL_S})"
        ),
    )
    parser.add_argument(
        "--stale-after",
        type=float,
        default=STALE_RUNNING_AFTER_S,
        metavar="SECONDS",
        help=f"staleness threshold in seconds (default: {STALE_RUNNING_AFTER_S})",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="render one snapshot as plain text and exit",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Parse the four board flags and delegate to :func:`run_run_board`."""
    parser = _build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    return run_run_board(
        db_path=args.db,
        refresh_interval=args.refresh_interval,
        stale_after=args.stale_after,
        once=args.once,
    )


if __name__ == "__main__":  # pragma: no cover - module entrypoint
    raise SystemExit(main())
