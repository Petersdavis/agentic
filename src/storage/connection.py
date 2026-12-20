"""Enforced SQLite connections with ``PRAGMA foreign_keys = ON``.

Foreign key enforcement in SQLite is connection state, not schema state: every
new connection defaults to ``PRAGMA foreign_keys = OFF``. This module is
therefore the single place where a connection is opened, and it verifies the
pragma instead of trusting the assignment
(``docs/decisions/0008-direct-sql-foreign-key-enforcement.md``).

The only exception is :mod:`storage.migrations`, which may disable the pragma
around a table rebuild through
:func:`storage.migrations.foreign_keys_disabled`.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Optional

#: Timeout used when a caller does not specify one.
DEFAULT_TIMEOUT = 5.0


class ForeignKeyEnforcementError(RuntimeError, sqlite3.OperationalError):
    """Raised when ``PRAGMA foreign_keys`` cannot be enabled or verified.

    Also a :class:`sqlite3.OperationalError` so callers that treat a connection
    failure as a driver error keep working.
    """


def verify_foreign_keys(
    connection: sqlite3.Connection,
    *,
    db_path: Optional[str] = None,
    read_only: bool = False,
) -> sqlite3.Connection:
    """Return ``connection`` after confirming ``PRAGMA foreign_keys`` is ``1``."""
    row = connection.execute("PRAGMA foreign_keys;").fetchone()
    observed = None if row is None else int(row[0])
    if observed != 1:
        raise ForeignKeyEnforcementError(
            f"PRAGMA foreign_keys is {observed} after enabling it "
            f"(db_path={db_path}, read_only={read_only}); refusing to use a "
            "connection with foreign keys disabled."
        )
    return connection


def enable_foreign_keys(
    connection: sqlite3.Connection, *, db_path: Optional[str] = None
) -> sqlite3.Connection:
    """Enable foreign keys on an open connection and return it.

    SQLite treats the pragma as a silent no-op inside a transaction, so an open
    transaction is rejected instead of yielding an unenforced connection.
    """
    if connection.in_transaction:
        raise ForeignKeyEnforcementError(
            "PRAGMA foreign_keys cannot be enabled inside a transaction "
            f"(db_path={db_path}); commit or roll back first."
        )
    connection.execute("PRAGMA foreign_keys = ON;")
    return verify_foreign_keys(connection, db_path=db_path)


def connect_enforced(
    db_path: str | Path,
    *,
    read_only: bool = False,
    timeout: float = DEFAULT_TIMEOUT,
    **kwargs: Any,
) -> sqlite3.Connection:
    """Open a connection with ``PRAGMA foreign_keys = ON`` verified.

    ``read_only`` opens ``file:<db_path>?mode=ro`` so the database file is
    never created or written (``docs/decisions/0002-run-board-ui.md``) and adds
    ``PRAGMA query_only = ON``. Every other keyword argument is forwarded to
    :func:`sqlite3.connect` unchanged.
    """
    target = str(db_path)
    if read_only:
        connection = sqlite3.connect(
            f"file:{target}?mode=ro", uri=True, timeout=timeout, **kwargs
        )
    else:
        connection = sqlite3.connect(target, timeout=timeout, **kwargs)
    connection.row_factory = sqlite3.Row
    try:
        enable_foreign_keys(connection, db_path=target)
        if read_only:
            connection.execute("PRAGMA query_only = ON;")
    except Exception:
        connection.close()
        raise
    return connection
