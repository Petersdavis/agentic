"""Run registry repository over the ``runs`` and ``run_events`` tables.

Follows the repository pattern on top of :class:`storage.sqlite.SqliteStore`
in the same style as :class:`storage.task_store.PlanStore`: the store instance
is injected, no schema is created or migrated here, and every public method
accepts plain values and returns plain dictionaries (or :class:`RunRecord`).

Contracts implemented here are owned by
``docs/decisions/0001-run-registry-contracts.md`` (columns, event kinds,
per-field caps, head-only truncation, ``seq`` allocation, idempotent close) and
``docs/decisions/0002-run-board-ui.md`` section 5 (stale-running rule). The
numeric staleness threshold is *not* owned by this module: callers pass
``threshold_seconds`` in.
"""

from __future__ import annotations

import datetime
import json
import os
import socket
import sqlite3
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields
from typing import Any, Optional

from storage.migrations import utc_now_iso
from storage.sqlite import SqliteStore

# -- run statuses --------------------------------------------------------

RUN_STATUS_RUNNING = "running"
RUN_STATUS_SUCCEEDED = "succeeded"
RUN_STATUS_FAILED = "failed"
RUN_STATUS_CANCELLED = "cancelled"

#: Every value accepted by the ``runs.status`` CHECK constraint.
RUN_STATUSES: tuple[str, ...] = (
    RUN_STATUS_RUNNING,
    RUN_STATUS_SUCCEEDED,
    RUN_STATUS_FAILED,
    RUN_STATUS_CANCELLED,
)

#: Statuses a run may be closed with; ``running`` is deliberately absent.
TERMINAL_RUN_STATUSES: tuple[str, ...] = (
    RUN_STATUS_SUCCEEDED,
    RUN_STATUS_FAILED,
    RUN_STATUS_CANCELLED,
)

# -- roles and event kinds ----------------------------------------------

#: Closed set of ``runs.role`` values. Off-list values are coerced to
#: ``"other"`` by writers; the column itself carries no CHECK constraint.
ROLE_VALUES: tuple[str, ...] = (
    "orchestrator",
    "task_expounder",
    "task_chunker",
    "task_groomer",
    "worker",
    "memory_manager",
    "other",
)

#: Validated in Python (never by a CHECK constraint), so adding a kind is a
#: one-line change and never a migration.
EVENT_KINDS: tuple[str, ...] = (
    "prompt",
    "llm_request",
    "tool_call",
    "tool_result",
    "stage",
    "output",
    "error",
)

# -- truncation and payload caps ----------------------------------------

#: Head-only cap for the canonical ``runs.prompt`` column.
_PROMPT_MAX_CHARS = 20000
#: Head-only cap for the canonical ``runs.output`` column.
_OUTPUT_MAX_CHARS = 20000
#: Head-only cap for the ``runs.error`` column.
_ERROR_MAX_CHARS = 2000
#: Hard cap on serialized ``run_events.payload_json``, in UTF-8 bytes.
_MAX_PAYLOAD_BYTES = 32768

#: Per-kind, per-field character caps applied before serialization.
_EVENT_FIELD_CAPS: dict[str, dict[str, int]] = {
    "prompt": {"preview": 500},
    "llm_request": {"prompt_preview": 2000},
    "tool_call": {"command": 2000},
    "tool_result": {"line": 1000, "stdout": 4000, "stderr": 4000},
    "stage": {"detail": 1000},
    "output": {"preview": 500},
    "error": {"message": 2000, "traceback": 8000},
}

# -- column lists --------------------------------------------------------

#: The 21 ``STRICT`` columns of ``runs``, in migration v5 order.
_RUN_COLUMNS: tuple[str, ...] = (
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
)

#: The 5 ``STRICT`` columns of ``run_events`` (no ``id``, no ``created_at``).
_EVENT_COLUMNS: tuple[str, ...] = ("run_id", "seq", "ts", "kind", "payload_json")

_RUN_COLUMN_LIST = ", ".join(_RUN_COLUMNS)
_EVENT_COLUMN_LIST = ", ".join(_EVENT_COLUMNS)

#: ``runs.role`` bucketed onto ``ROLE_VALUES``; NULL and off-list values fall
#: into the ``"other"`` bucket the way the writers intend.
_ROLE_BUCKET_SQL = (
    "CASE WHEN role IN ("
    + ", ".join(f"'{value}'" for value in ROLE_VALUES)
    + ") THEN role ELSE 'other' END"
)


def truncate_text(text: str, max_chars: int) -> tuple[str, bool]:
    """Head-truncate ``text`` to ``max_chars`` and report whether it was cut.

    Head-only by contract: the tail is dropped and the marker
    ``\\n... [truncated N chars]`` is appended, where ``N`` is the number of
    characters dropped.
    """
    if len(text) <= max_chars:
        return text, False
    dropped = len(text) - max_chars
    return f"{text[:max_chars]}\n... [truncated {dropped} chars]", True


def prepare_event_payload(kind: str, payload: Mapping[str, Any]) -> str:
    """Validate ``kind``, apply per-field caps, and return compact JSON.

    Unknown kinds raise :class:`ValueError`. No payload key is required: caps
    are applied to any capped string value that is present. A payload that
    still exceeds :data:`_MAX_PAYLOAD_BYTES` UTF-8 bytes after truncation
    raises :class:`ValueError` rather than being written oversized.
    """
    _validate_event_kind(kind)
    caps = _EVENT_FIELD_CAPS.get(kind, {})
    capped = {
        key: _cap_field(value, caps.get(key)) for key, value in payload.items()
    }
    serialized = _compact_json(capped)
    _require_payload_size(serialized)
    return serialized


@dataclass(frozen=True)
class RunRecord:
    """Read type mirroring the 21 ``runs`` columns."""

    run_id: str
    role: str
    status: str
    started_at: str
    parent_run_id: Optional[str] = None
    pipeline: Optional[str] = None
    task_id: Optional[str] = None
    attempt: Optional[int] = None
    ended_at: Optional[str] = None
    pid: Optional[int] = None
    host: Optional[str] = None
    project: Optional[str] = None
    conversation_id: Optional[str] = None
    workspace: Optional[str] = None
    branch: Optional[str] = None
    model: Optional[str] = None
    prompt: Optional[str] = None
    output: Optional[str] = None
    error: Optional[str] = None
    tokens: Optional[int] = None
    metadata: Optional[str] = None

    @classmethod
    def from_row(cls, row: sqlite3.Row | Mapping[str, Any]) -> "RunRecord":
        """Build a record from a ``sqlite3.Row`` or a column-keyed mapping."""
        values = dict(row)
        known = {field.name for field in fields(cls)}
        return cls(**{key: value for key, value in values.items() if key in known})


class RunStore:
    """SQLite-backed run registry repository."""

    def __init__(self, store: SqliteStore) -> None:
        self._store = store

    @property
    def store(self) -> SqliteStore:
        return self._store

    # -- runs ------------------------------------------------------------

    def create_run(
        self,
        *,
        role: Optional[str] = None,
        pipeline: Optional[str] = None,
        task: Optional[str] = None,
        attempt: int = 1,
        parent_run_id: Optional[str] = None,
        prompt: Optional[str] = None,
        status: str = RUN_STATUS_RUNNING,
        run_id: Optional[str] = None,
    ) -> str:
        """Insert a run row and return its ``run_id``."""
        resolved_status = _require_run_status(status)
        resolved_run_id = run_id if run_id is not None else self._default_run_id()
        with self._store.transaction() as connection:
            connection.execute(
                """
                INSERT INTO runs (
                    run_id, parent_run_id, role, pipeline, task_id, attempt,
                    status, started_at, prompt
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    resolved_run_id,
                    parent_run_id,
                    _coerce_role(role),
                    pipeline,
                    task,
                    attempt,
                    resolved_status,
                    utc_now_iso(),
                    _truncate_optional(prompt, _PROMPT_MAX_CHARS),
                ),
            )
        return resolved_run_id

    def close_run(
        self,
        run_id: str,
        status: str,
        *,
        output: Optional[str] = None,
        tokens: Optional[int] = None,
        error: Optional[str] = None,
        ended_at: Optional[datetime.datetime] = None,
    ) -> bool:
        """Move a ``running`` run to a terminal status; report whether it moved.

        First close wins: the conditional ``status = 'running'`` predicate makes
        a second close (or an unknown ``run_id``) a no-op returning ``False``.
        """
        if status not in TERMINAL_RUN_STATUSES:
            raise ValueError(
                f"close_run requires one of {TERMINAL_RUN_STATUSES}, got {status!r}."
            )
        ended_at_value = (
            _format_timestamp(ended_at) if ended_at is not None else utc_now_iso()
        )
        with self._store.transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE runs
                SET status = ?, ended_at = ?, output = ?, error = ?, tokens = ?
                WHERE run_id = ? AND status = ?;
                """,
                (
                    status,
                    ended_at_value,
                    _truncate_optional(output, _OUTPUT_MAX_CHARS),
                    _truncate_optional(error, _ERROR_MAX_CHARS),
                    tokens,
                    run_id,
                    RUN_STATUS_RUNNING,
                ),
            )
            transitioned = cursor.rowcount > 0
        return transitioned

    # -- events ----------------------------------------------------------

    def append_event(
        self,
        run_id: str,
        kind: str,
        payload: Mapping[str, Any] | Sequence[Any] | str,
        *,
        ts: Optional[datetime.datetime] = None,
    ) -> int:
        """Append one ``run_events`` row and return its per-run ``seq``."""
        _validate_event_kind(kind)
        payload_json = _serialize_payload(kind, payload)
        ts_value = _format_timestamp(ts) if ts is not None else utc_now_iso()
        with self._store.transaction() as connection:
            row = connection.execute(
                """
                SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq
                FROM run_events WHERE run_id = ?;
                """,
                (run_id,),
            ).fetchone()
            seq = int(row["next_seq"])
            connection.execute(
                """
                INSERT INTO run_events (run_id, seq, ts, kind, payload_json)
                VALUES (?, ?, ?, ?, ?);
                """,
                (run_id, seq, ts_value, kind, payload_json),
            )
        return seq

    # -- reads -----------------------------------------------------------

    def get_run(self, run_id: str) -> Optional[dict[str, Any]]:
        """Return the full run row as a dict, or ``None`` when unknown."""
        with self._store.connection() as connection:
            row = connection.execute(
                f"SELECT {_RUN_COLUMN_LIST} FROM runs WHERE run_id = ?;",
                (run_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_runs(
        self,
        *,
        status: Optional[str] = None,
        role: Optional[str] = None,
        pipeline: Optional[str] = None,
        parent_run_id: Optional[str] = None,
        active_only: bool = False,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List run rows newest-first, applying the supplied filters."""
        clauses: list[str] = []
        params: list[Any] = []
        if active_only:
            clauses.append("status = ?")
            params.append(RUN_STATUS_RUNNING)
        for column, value in (
            ("status", status),
            ("role", role),
            ("pipeline", pipeline),
            ("parent_run_id", parent_run_id),
        ):
            if value is not None:
                clauses.append(f"{column} = ?")
                params.append(value)
        sql = f"SELECT {_RUN_COLUMN_LIST} FROM runs"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY started_at DESC, run_id DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        with self._store.connection() as connection:
            rows = connection.execute(sql + ";", tuple(params)).fetchall()
        return [dict(row) for row in rows]

    def list_events(
        self,
        run_id: str,
        *,
        after_seq: int = 0,
        limit: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        """List one run's events in ``seq`` order, optionally after a ``seq``."""
        sql = (
            f"SELECT {_EVENT_COLUMN_LIST} FROM run_events "
            "WHERE run_id = ? AND seq > ? ORDER BY seq ASC"
        )
        params: list[Any] = [run_id, after_seq]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        with self._store.connection() as connection:
            rows = connection.execute(sql + ";", tuple(params)).fetchall()
        return [dict(row) for row in rows]

    # -- staleness and aggregation --------------------------------------

    def find_stale_runs(
        self,
        now: Optional[datetime.datetime] = None,
        *,
        threshold_seconds: int,
    ) -> list[RunRecord]:
        """Return ``running`` runs that look abandoned.

        A row is stale when it started more than ``threshold_seconds`` ago
        **and** its recorded pid is not provably alive
        (``docs/decisions/0002-run-board-ui.md`` section 5). Liveness is
        undetermined — and the timestamp-only rule decides — when the pid is
        NULL, when the recorded host differs from this host, or when
        ``os.kill(pid, 0)`` raises an ``OSError`` other than
        ``ProcessLookupError`` / ``PermissionError``.
        """
        reference = (
            _as_utc(now)
            if now is not None
            else datetime.datetime.now(datetime.timezone.utc)
        )
        cutoff = _format_timestamp(
            reference - datetime.timedelta(seconds=threshold_seconds)
        )
        with self._store.connection() as connection:
            rows = connection.execute(
                f"SELECT {_RUN_COLUMN_LIST} FROM runs WHERE status = ? "
                "ORDER BY started_at ASC, run_id ASC;",
                (RUN_STATUS_RUNNING,),
            ).fetchall()
        local_host = socket.gethostname()
        stale: list[RunRecord] = []
        for row in rows:
            record = RunRecord.from_row(row)
            if record.started_at >= cutoff:
                continue
            if _pid_is_alive(record.pid, record.host, local_host) is True:
                continue
            stale.append(record)
        return stale

    def role_counts(self) -> list[dict[str, Any]]:
        """Return per-role active/inactive/total counts, sorted by role."""
        with self._store.connection() as connection:
            rows = connection.execute(
                f"""
                SELECT
                    {_ROLE_BUCKET_SQL} AS role,
                    SUM(CASE WHEN status = ? THEN 1 ELSE 0 END) AS active,
                    SUM(CASE WHEN status <> ? THEN 1 ELSE 0 END) AS inactive,
                    COUNT(*) AS total
                FROM runs
                GROUP BY 1
                ORDER BY role ASC;
                """,
                (RUN_STATUS_RUNNING, RUN_STATUS_RUNNING),
            ).fetchall()
        return [
            {
                "role": str(row["role"]),
                "active": int(row["active"]),
                "inactive": int(row["inactive"]),
                "total": int(row["total"]),
            }
            for row in rows
        ]

    # -- internals -------------------------------------------------------

    @staticmethod
    def _default_run_id() -> str:
        """Mint a fresh ``run_<32 hex>`` identifier."""
        return "run_" + uuid.uuid4().hex


def _validate_event_kind(kind: str) -> None:
    if kind not in EVENT_KINDS:
        raise ValueError(f"Unknown run event kind: {kind!r}.")


def _require_run_status(status: str) -> str:
    if status not in RUN_STATUSES:
        raise ValueError(f"Unknown run status: {status!r}.")
    return status


def _coerce_role(role: Optional[str]) -> str:
    """Coerce an unknown or missing role to ``"other"``."""
    return role if role in ROLE_VALUES else "other"


def _cap_field(value: Any, cap: Optional[int]) -> Any:
    if cap is None or not isinstance(value, str):
        return value
    capped, _ = truncate_text(value, cap)
    return capped


def _compact_json(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _require_payload_size(serialized: str) -> None:
    size = len(serialized.encode("utf-8"))
    if size > _MAX_PAYLOAD_BYTES:
        raise ValueError(
            f"Serialized run event payload is {size} UTF-8 bytes, "
            f"exceeding the {_MAX_PAYLOAD_BYTES}-byte cap."
        )


def _serialize_payload(
    kind: str, payload: Mapping[str, Any] | Sequence[Any] | str
) -> str:
    """Return the ``payload_json`` text for an event payload."""
    if isinstance(payload, str):
        return payload
    if isinstance(payload, Mapping):
        return prepare_event_payload(kind, payload)
    serialized = _compact_json(list(payload))
    _require_payload_size(serialized)
    return serialized


def _truncate_optional(text: Optional[str], max_chars: int) -> Optional[str]:
    if text is None:
        return None
    truncated, _ = truncate_text(text, max_chars)
    return truncated


def _as_utc(value: datetime.datetime) -> datetime.datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=datetime.timezone.utc)
    return value.astimezone(datetime.timezone.utc)


def _format_timestamp(value: datetime.datetime) -> str:
    """Format an instant as UTC ISO-8601 with millisecond precision."""
    return _as_utc(value).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _pid_is_alive(
    pid: Optional[int], host: Optional[str], local_host: str
) -> Optional[bool]:
    """Probe ``os.kill(pid, 0)``; ``None`` means liveness is undetermined."""
    if pid is None:
        return None
    if host is not None and host != local_host:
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
