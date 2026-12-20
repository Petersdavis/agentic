"""Versioned, checksummed schema migrations for the SQLite store.

The migration application logic is intentionally pure with respect to the
connection: :func:`apply_pending_migrations` takes an open
:class:`sqlite3.Connection` and a sequence of :class:`SchemaMigration`
objects. This keeps migration mechanics independent from connection
configuration and lets tests exercise migrations against ``:memory:``
databases directly.
"""

from __future__ import annotations

import contextlib
import datetime
import hashlib
import sqlite3
from dataclasses import dataclass
from typing import Callable, Iterator, List, Optional, Sequence

# ``MIGRATION_SQL_BY_VERSION`` is imported here so callers of the runner can
# resolve a version's SQL without reaching into the schema module directly.
from storage.schema import (
    MIGRATION_001_CORE_MEMORY_SQL,
    MIGRATION_002_UNIFIED_PLAN_SCHEMA_SQL,
    MIGRATION_003_PROJECT_REGISTRY_SQL,
    MIGRATION_004_EMBEDDING_QUANTIZATION_FLOAT32_SQL,
    MIGRATION_005_RUNS_AND_RUN_EVENTS_SQL,
    MIGRATION_SQL_BY_VERSION,
    V6_MIGRATION_SQL,
)


class SchemaMigrationError(RuntimeError):
    """Raised when a migration fails, is duplicated, or fails checksum validation."""


class _ForeignKeyCheckError(SchemaMigrationError, sqlite3.IntegrityError):
    """Raised when ``PRAGMA foreign_key_check`` reports violations.

    The migration must not commit an unverified foreign-key graph
    (``docs/decisions/0008-direct-sql-foreign-key-enforcement.md``), so the
    violation aborts the migration. The error is both a
    :class:`SchemaMigrationError` and a :class:`sqlite3.IntegrityError` so
    either contract is satisfied by one exception.
    """


#: Migration versions that rebuild tables and therefore must run with
#: ``PRAGMA foreign_keys`` disabled outside the migration transaction, with
#: ``PRAGMA foreign_key_check`` verified before the commit.
FOREIGN_KEYS_OFF_VERSIONS: frozenset[int] = frozenset({6})

#: Plans whose ``project`` names a missing ``projects`` row
#: (``docs/decisions/0007-plans-project-foreign-key.md``).
_ORPHAN_PLAN_SQL = """
SELECT p.id AS plan_id, p.project AS project
FROM plans p
WHERE NOT EXISTS (SELECT 1 FROM projects WHERE projects.id = p.project)
ORDER BY p.id ASC;
"""


@dataclass(frozen=True)
class SchemaMigration:
    """A versioned, checksummed forward SQLite migration."""

    version: int
    name: str
    sql: str
    post_hook: Optional[Callable[[sqlite3.Connection], None]] = None
    requires_foreign_keys_off: bool = False

    @property
    def checksum(self) -> str:
        """Stable SHA-256 checksum of the migration version, name, and SQL."""
        normalized = "\n".join(
            line.rstrip() for line in self.sql.strip().splitlines()
        )
        payload = f"{self.version}:{self.name}:{normalized}"
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _require_no_open_transaction(connection: sqlite3.Connection) -> None:
    """Reject foreign-key toggling while a transaction is open.

    SQLite treats ``PRAGMA foreign_keys`` as a silent no-op inside a
    transaction, so toggling it there would leave the rebuild running with
    foreign keys on.
    """
    if connection.in_transaction:
        raise RuntimeError(
            "PRAGMA foreign_keys cannot be changed inside a transaction; "
            "commit or roll back before running a migration that needs it."
        )


def _foreign_keys_enabled(connection: sqlite3.Connection) -> bool:
    """Return the connection's current ``PRAGMA foreign_keys`` value."""
    row = connection.execute("PRAGMA foreign_keys;").fetchone()
    return row is not None and int(row[0]) == 1


def _set_foreign_keys(connection: sqlite3.Connection, enabled: bool) -> None:
    """Issue ``PRAGMA foreign_keys = ON/OFF`` outside a transaction and verify it."""
    _require_no_open_transaction(connection)
    expected = 1 if enabled else 0
    connection.execute(f"PRAGMA foreign_keys = {'ON' if enabled else 'OFF'};")
    row = connection.execute("PRAGMA foreign_keys;").fetchone()
    observed = None if row is None else int(row[0])
    if observed != expected:
        raise SchemaMigrationError(
            f"PRAGMA foreign_keys reported {observed!r} after it was set to "
            f"{expected}; refusing to run a migration with an unverified "
            "foreign-key setting."
        )


@contextlib.contextmanager
def foreign_keys_disabled(connection: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Yield with ``PRAGMA foreign_keys`` disabled, restoring the prior value.

    Only the migration runner may use this: a table rebuild must drop parent
    tables without cascade-deleting their children
    (``docs/decisions/0008-direct-sql-foreign-key-enforcement.md``). The
    caller's setting is restored in a ``finally`` so a commit and a rollback
    leave the connection exactly as it was found.
    """
    _require_no_open_transaction(connection)
    previous = _foreign_keys_enabled(connection)
    _set_foreign_keys(connection, False)
    try:
        yield connection
    finally:
        if connection.in_transaction:
            connection.rollback()
        _set_foreign_keys(connection, previous)


def _check_foreign_key_violations(
    connection: sqlite3.Connection, migration: SchemaMigration
) -> None:
    """Raise unless ``PRAGMA foreign_key_check`` reports zero rows."""
    rows = connection.execute("PRAGMA foreign_key_check;").fetchall()
    if not rows:
        return
    details = "\n".join(
        f"  table={row[0]} rowid={row[1]} parent={row[2]} fk={row[3]}" for row in rows
    )
    raise _ForeignKeyCheckError(
        f"Migration v{migration.version} ('{migration.name}') left {len(rows)} "
        f"foreign-key violation(s); rolling back:\n{details}"
    )


def _v6_reject_orphan_plans(connection: sqlite3.Connection) -> None:
    """Block migration v6 while a ``plans.project`` names a missing project."""
    rows = connection.execute(_ORPHAN_PLAN_SQL).fetchall()
    if not rows:
        return
    offending = "\n".join(
        f"  plan_id={row[0]!r} project={row[1]!r}" for row in rows
    )
    raise SchemaMigrationError(
        f"Migration v6 blocked: {len(rows)} plan(s) name a project that is not "
        "in the projects registry.\n"
        f"{offending}\n"
        "Register the missing project(s) in the projects registry (or correct "
        "plans.project) and re-run the migration. No rows were changed."
    )


def _requires_foreign_keys_off(migration: SchemaMigration) -> bool:
    """Return whether a migration needs the foreign-key-off rebuild path."""
    return (
        migration.requires_foreign_keys_off
        or migration.version in FOREIGN_KEYS_OFF_VERSIONS
    )


BUILTIN_MIGRATIONS: List[SchemaMigration] = [
    SchemaMigration(
        version=1,
        name="001_core_memory_schema",
        sql=MIGRATION_001_CORE_MEMORY_SQL,
    ),
    SchemaMigration(
        version=2,
        name="002_unified_plan_task_schema",
        sql=MIGRATION_002_UNIFIED_PLAN_SCHEMA_SQL,
    ),
    SchemaMigration(
        version=3,
        name="003_project_registry_schema",
        sql=MIGRATION_003_PROJECT_REGISTRY_SQL,
    ),
    SchemaMigration(
        version=4,
        name="004_embedding_quantization_float32",
        sql=MIGRATION_004_EMBEDDING_QUANTIZATION_FLOAT32_SQL,
    ),
    SchemaMigration(
        version=5,
        name="005_runs_and_run_events",
        sql=MIGRATION_005_RUNS_AND_RUN_EVENTS_SQL,
    ),
    SchemaMigration(
        version=6,
        name="v6_task_identity",
        sql=V6_MIGRATION_SQL,
        post_hook=_v6_reject_orphan_plans,
        requires_foreign_keys_off=True,
    ),
]


def utc_now_iso() -> str:
    """Return a UTC ISO-8601 timestamp with millisecond precision."""
    now = datetime.datetime.now(datetime.timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def split_sql_statements(sql: str) -> List[str]:
    """Split a SQL script into individual executable statements safely.

    Uses :func:`sqlite3.complete_statement` so semicolons inside string
    literals and trigger bodies are not treated as statement boundaries.
    """
    statements: List[str] = []
    buffer: List[str] = []
    for line in sql.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("--"):
            continue
        buffer.append(line)
        joined = "\n".join(buffer)
        if sqlite3.complete_statement(joined):
            statements.append(joined.strip())
            buffer.clear()
    if buffer:
        remainder = "\n".join(buffer).strip()
        if remainder:
            statements.append(remainder)
    return statements


def validate_migrations(migrations: Sequence[SchemaMigration]) -> None:
    """Ensure migration versions are unique and non-negative."""
    seen: set[int] = set()
    for migration in migrations:
        if migration.version < 1:
            raise SchemaMigrationError(
                f"Migration version must be >= 1, got {migration.version}."
            )
        if migration.version in seen:
            raise SchemaMigrationError(
                f"Duplicate migration version {migration.version} "
                f"('{migration.name}')."
            )
        seen.add(migration.version)


def ensure_migrations_table(connection: sqlite3.Connection) -> None:
    """Create the ``schema_migrations`` bookkeeping table if needed."""
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL UNIQUE,
            checksum TEXT NOT NULL,
            applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
        ) STRICT;
        """
    )


def applied_migrations(connection: sqlite3.Connection) -> List[dict]:
    """Return applied migrations ordered by version."""
    ensure_migrations_table(connection)
    rows = connection.execute(
        "SELECT version, name, checksum, applied_at "
        "FROM schema_migrations ORDER BY version ASC;"
    ).fetchall()
    return [dict(row) for row in rows]


def apply_pending_migrations(
    connection: sqlite3.Connection,
    migrations: Sequence[SchemaMigration],
) -> int:
    """Apply all pending migrations atomically and return the schema version.

    Each migration runs inside its own ``BEGIN IMMEDIATE`` transaction along
    with the ``schema_migrations`` bookkeeping insert. Previously applied
    migrations are verified against their checksum; a mismatch raises
    :class:`SchemaMigrationError` without modifying the database.

    A migration that rebuilds tables declares
    ``requires_foreign_keys_off=True`` (or is listed in
    :data:`FOREIGN_KEYS_OFF_VERSIONS`). It runs with ``PRAGMA foreign_keys``
    disabled outside its transaction, and its graph is verified with
    ``PRAGMA foreign_key_check`` before the commit; the caller's pragma value
    is restored afterwards whether the migration committed or rolled back.
    """
    ordered = sorted(migrations, key=lambda item: item.version)
    validate_migrations(ordered)
    ensure_migrations_table(connection)

    applied_by_version = {
        int(row["version"]): row for row in applied_migrations(connection)
    }

    for migration in ordered:
        existing = applied_by_version.get(migration.version)
        if existing is not None:
            if existing["checksum"] != migration.checksum:
                raise SchemaMigrationError(
                    f"Schema migration v{migration.version} "
                    f"('{migration.name}') checksum mismatch: "
                    f"expected {existing['checksum']}, got {migration.checksum}."
                )
            continue

        if _requires_foreign_keys_off(migration):
            with foreign_keys_disabled(connection):
                _apply_migration(connection, migration, verify_foreign_keys=True)
        else:
            _apply_migration(connection, migration, verify_foreign_keys=False)

    row = connection.execute(
        "SELECT COALESCE(MAX(version), 0) AS current_version "
        "FROM schema_migrations;"
    ).fetchone()
    return int(row["current_version"]) if row is not None else 0


def _apply_migration(
    connection: sqlite3.Connection,
    migration: SchemaMigration,
    *,
    verify_foreign_keys: bool,
) -> None:
    """Run one migration and its bookkeeping insert in a single transaction."""
    connection.execute("BEGIN IMMEDIATE;")
    try:
        for statement in split_sql_statements(migration.sql):
            connection.execute(statement)
        if migration.post_hook is not None:
            migration.post_hook(connection)
        connection.execute(
            """
            INSERT INTO schema_migrations (version, name, checksum, applied_at)
            VALUES (?, ?, ?, ?);
            """,
            (
                migration.version,
                migration.name,
                migration.checksum,
                utc_now_iso(),
            ),
        )
        if verify_foreign_keys:
            _check_foreign_key_violations(connection, migration)
        connection.commit()
    except Exception as exc:  # noqa: BLE001 - wrap in domain error
        connection.rollback()
        if isinstance(exc, SchemaMigrationError):
            raise
        raise SchemaMigrationError(
            f"Failed applying migration v{migration.version} "
            f"('{migration.name}'): {exc}"
        ) from exc
