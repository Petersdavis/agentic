"""Versioned, checksummed schema migrations for the SQLite store.

The migration application logic is intentionally pure with respect to the
connection: :func:`apply_pending_migrations` takes an open
:class:`sqlite3.Connection` and a sequence of :class:`SchemaMigration`
objects. This keeps migration mechanics independent from connection
configuration and lets tests exercise migrations against ``:memory:``
databases directly.
"""

from __future__ import annotations

import datetime
import hashlib
import sqlite3
from dataclasses import dataclass
from typing import Callable, List, Optional, Sequence

from storage.schema import (
    MIGRATION_001_CORE_MEMORY_SQL,
    MIGRATION_002_UNIFIED_PLAN_SCHEMA_SQL,
    MIGRATION_003_PROJECT_REGISTRY_SQL,
    MIGRATION_004_EMBEDDING_QUANTIZATION_FLOAT32_SQL,
    MIGRATION_005_RUNS_AND_RUN_EVENTS_SQL,
)


class SchemaMigrationError(RuntimeError):
    """Raised when a migration fails, is duplicated, or fails checksum validation."""


@dataclass(frozen=True)
class SchemaMigration:
    """A versioned, checksummed forward SQLite migration."""

    version: int
    name: str
    sql: str
    post_hook: Optional[Callable[[sqlite3.Connection], None]] = None

    @property
    def checksum(self) -> str:
        """Stable SHA-256 checksum of the migration version, name, and SQL."""
        normalized = "\n".join(
            line.rstrip() for line in self.sql.strip().splitlines()
        )
        payload = f"{self.version}:{self.name}:{normalized}"
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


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
            connection.commit()
        except Exception as exc:  # noqa: BLE001 - wrap in domain error
            connection.rollback()
            if isinstance(exc, SchemaMigrationError):
                raise
            raise SchemaMigrationError(
                f"Failed applying migration v{migration.version} "
                f"('{migration.name}'): {exc}"
            ) from exc

    row = connection.execute(
        "SELECT COALESCE(MAX(version), 0) AS current_version "
        "FROM schema_migrations;"
    ).fetchone()
    return int(row["current_version"]) if row is not None else 0
