"""SQLite connection bootstrap, PRAGMA configuration, and upgrade hooks.

This module owns *database plumbing only*: resolving the database path,
opening configured connections, applying PRAGMAs, running migrations on
first use, and invoking connection hooks (for example loading
``sqlite-vec``). Memory persistence lives in :mod:`storage.memory_store`
and plan/task persistence lives in :mod:`storage.task_store`.
"""

from __future__ import annotations

import contextlib
import math
import os
import sqlite3
import struct
import threading
from pathlib import Path
from typing import Any, Callable, Iterator, List, Optional, Sequence

from storage.connection import (
    connect_enforced,
    enable_foreign_keys as _enable_foreign_keys,
)
from storage.migrations import (
    BUILTIN_MIGRATIONS,
    SchemaMigration,
    apply_pending_migrations,
    utc_now_iso,
)
from storage.schema import DEFAULT_DB_RELATIVE_PATH

ConnectionHook = Callable[[sqlite3.Connection], None]

_REPO_ROOT = Path(__file__).resolve().parents[2]


def connect(db_path: str | Path, **kwargs: Any) -> sqlite3.Connection:
    """Open a connection with ``PRAGMA foreign_keys = ON`` enforced and verified.

    Keyword arguments are forwarded to :func:`sqlite3.connect` unchanged.
    """
    return connect_enforced(db_path, **kwargs)


def enable_foreign_keys(connection: sqlite3.Connection) -> sqlite3.Connection:
    """Enable and verify ``PRAGMA foreign_keys`` on an open connection."""
    return _enable_foreign_keys(connection)


def resolve_db_path(
    db_path: Optional[str | Path] = None,
    repo_root: Optional[str | Path] = None,
) -> str | Path:
    """Resolve the canonical SQLite database path deterministically.

    Resolution order:
    1. Explicit ``db_path`` argument (``":memory:"`` is preserved verbatim).
    2. ``AGENTIC_DB_PATH`` environment variable (``":memory:"`` honored).
    3. ``<repo_root>/db/agentic.db`` when ``repo_root`` is provided.
    4. ``<repository root>/db/agentic.db``.
    """
    candidates: List[Optional[str]] = []
    if db_path is not None:
        raw = str(db_path)
        if raw == ":memory:":
            return ":memory:"
        return Path(raw).expanduser().resolve()

    env_path = os.getenv("AGENTIC_DB_PATH")
    if env_path:
        if env_path == ":memory:":
            return ":memory:"
        return Path(env_path).expanduser().resolve()

    root = Path(repo_root).expanduser().resolve() if repo_root else _REPO_ROOT
    return root / DEFAULT_DB_RELATIVE_PATH


def pack_f32_vector(vector: Sequence[float]) -> tuple[bytes, float]:
    """Pack floats into little-endian float32 bytes and compute the L2 norm."""
    values = [float(value) for value in vector]
    if not values:
        raise ValueError("Embedding vector must be non-empty.")
    norm = math.sqrt(sum(value * value for value in values))
    return struct.pack(f"<{len(values)}f", *values), norm


def unpack_f32_vector(blob: bytes) -> List[float]:
    """Unpack little-endian float32 bytes into a list of floats."""
    if len(blob) % 4 != 0:
        raise ValueError(f"Invalid float32 vector blob length: {len(blob)} bytes.")
    dimensions = len(blob) // 4
    return list(struct.unpack(f"<{dimensions}f", blob))


class SqliteStore:
    """Thread-safe SQLite connection manager with deterministic bootstrap."""

    def __init__(
        self,
        db_path: Optional[str | Path] = None,
        *,
        repo_root: Optional[str | Path] = None,
        migrations: Optional[Sequence[SchemaMigration]] = None,
        auto_bootstrap: bool = True,
        connection_hooks: Optional[Sequence[ConnectionHook]] = None,
    ) -> None:
        resolved = resolve_db_path(db_path, repo_root=repo_root)
        self._is_memory = str(resolved) == ":memory:"
        self.db_path: str | Path = ":memory:" if self._is_memory else Path(resolved)
        self._migrations: List[SchemaMigration] = sorted(
            list(migrations) if migrations is not None else list(BUILTIN_MIGRATIONS),
            key=lambda migration: migration.version,
        )
        self._connection_hooks: List[ConnectionHook] = list(connection_hooks or [])
        self._lock = threading.RLock()
        self._memory_connection: Optional[sqlite3.Connection] = None
        if auto_bootstrap:
            self.bootstrap()

    # -- connection lifecycle --------------------------------------------

    def add_connection_hook(self, hook: ConnectionHook) -> None:
        """Register a hook invoked on every new connection (e.g. sqlite-vec)."""
        with self._lock:
            self._connection_hooks.append(hook)
            if self._memory_connection is not None:
                hook(self._memory_connection)

    def _configure(self, connection: sqlite3.Connection) -> sqlite3.Connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 5000;")
        if not self._is_memory:
            connection.execute("PRAGMA journal_mode = WAL;")
            connection.execute("PRAGMA synchronous = NORMAL;")
        connection.execute("PRAGMA temp_store = MEMORY;")
        for hook in self._connection_hooks:
            hook(connection)
        return connection

    def _open(self) -> sqlite3.Connection:
        if self._is_memory:
            if self._memory_connection is None:
                self._memory_connection = self._configure(
                    connect(":memory:", check_same_thread=False)
                )
            return self._memory_connection

        assert isinstance(self.db_path, Path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        connection = connect(str(self.db_path), timeout=5.0, check_same_thread=False)
        return self._configure(connection)

    @contextlib.contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        """Yield a configured connection; file connections close on exit."""
        with self._lock:
            connection = self._open()
            try:
                yield connection
            finally:
                if not self._is_memory:
                    connection.close()

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Yield a connection wrapped in BEGIN IMMEDIATE / COMMIT / ROLLBACK."""
        with self.connection() as connection:
            connection.execute("BEGIN IMMEDIATE;")
            try:
                yield connection
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def close(self) -> None:
        """Close the persistent in-memory connection, if any."""
        with self._lock:
            if self._memory_connection is not None:
                self._memory_connection.close()
                self._memory_connection = None

    # -- bootstrap / introspection --------------------------------------

    def bootstrap(self) -> int:
        """Apply all pending migrations and return the current schema version."""
        with self.connection() as connection:
            return apply_pending_migrations(connection, self._migrations)

    def sync_builtin_migrations(self) -> int:
        """Merge newly registered built-in migrations and re-run bootstrap."""
        with self._lock:
            known_versions = {migration.version for migration in self._migrations}
            for migration in BUILTIN_MIGRATIONS:
                if migration.version not in known_versions:
                    self._migrations.append(migration)
            self._migrations.sort(key=lambda migration: migration.version)
            return self.bootstrap()

    def schema_version(self) -> int:
        """Return the highest applied migration version (0 when none)."""
        with self.connection() as connection:
            row = connection.execute(
                "SELECT COALESCE(MAX(version), 0) AS current_version "
                "FROM schema_migrations;"
            ).fetchone()
            return int(row["current_version"]) if row is not None else 0

    def list_tables(self) -> List[str]:
        """Return user-defined table names ordered alphabetically."""
        with self.connection() as connection:
            rows = connection.execute(
                """
                SELECT name FROM sqlite_master
                WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
                ORDER BY name ASC;
                """
            ).fetchall()
            return [str(row["name"]) for row in rows]

    def list_indexes(self) -> List[str]:
        """Return explicit index names ordered alphabetically."""
        with self.connection() as connection:
            rows = connection.execute(
                """
                SELECT name FROM sqlite_master
                WHERE type = 'index' AND name NOT LIKE 'sqlite_autoindex_%'
                ORDER BY name ASC;
                """
            ).fetchall()
            return [str(row["name"]) for row in rows]

    def health(self) -> dict:
        """Return a small diagnostic summary of the database connection."""
        return {
            "db_path": str(self.db_path),
            "is_memory": self._is_memory,
            "schema_version": self.schema_version(),
            "tables": self.list_tables(),
            "checked_at": utc_now_iso(),
        }


def bootstrap_store(
    db_path: Optional[str | Path] = None,
    *,
    repo_root: Optional[str | Path] = None,
    connection_hooks: Optional[Sequence[ConnectionHook]] = None,
) -> SqliteStore:
    """Create and bootstrap the primary SQLite store."""
    return SqliteStore(
        db_path=db_path,
        repo_root=repo_root,
        connection_hooks=connection_hooks,
        auto_bootstrap=True,
    )
