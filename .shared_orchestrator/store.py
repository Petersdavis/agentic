"""Primary SQLite store, migration-safe schema versioning, and canonical memory persistence.

Provides deterministic first-run database bootstrap, WAL + foreign-key PRAGMA
enforcement, checksummed forward migrations, and CRUD operations for:
  - memories
  - memory_embeddings
  - memory_provenance
  - memory_update_lineage
"""

from __future__ import annotations

import contextlib
import datetime
import hashlib
import json
import math
import os
import sqlite3
import struct
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence


DEFAULT_DB_FILENAME = "orchestrator.db"


@dataclass(frozen=True)
class SchemaMigration:
    """Represents a versioned, checksummed SQLite schema migration."""

    version: int
    name: str
    sql: str
    post_hook: Optional[Callable[[sqlite3.Connection], None]] = None

    @property
    def checksum(self) -> str:
        normalized = "\n".join(line.rstrip() for line in self.sql.strip().splitlines())
        return hashlib.sha256(f"{self.version}:{self.name}:{normalized}".encode("utf-8")).hexdigest()


MIGRATION_001_CORE_MEMORY_SQL = """
CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY,
    project TEXT NOT NULL DEFAULT 'default' CHECK (length(trim(project)) > 0),
    scope TEXT NOT NULL DEFAULT 'project'
        CHECK (scope IN ('global', 'project', 'task')),
    category TEXT NOT NULL DEFAULT 'discovery'
        CHECK (category IN ('discovery', 'architecture', 'convention', 'gotcha', 'dependency', 'test', 'general')),
    content TEXT NOT NULL CHECK (length(trim(content)) > 0),
    summary TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(tags_json)),
    metadata_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(metadata_json)),
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'superseded', 'archived')),
    version INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
) STRICT;

CREATE TABLE IF NOT EXISTS memory_embeddings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    model_name TEXT NOT NULL CHECK (length(trim(model_name)) > 0),
    quantization TEXT NOT NULL DEFAULT 'int8' CHECK (length(trim(quantization)) > 0),
    dimensions INTEGER NOT NULL CHECK (dimensions > 0),
    vector_blob BLOB NOT NULL CHECK (length(vector_blob) = dimensions * 4),
    vector_norm REAL NOT NULL DEFAULT 1.0 CHECK (vector_norm >= 0.0),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (memory_id, model_name)
) STRICT;

CREATE TABLE IF NOT EXISTS memory_provenance (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    source_type TEXT NOT NULL
        CHECK (source_type IN ('worker_log', 'orchestrator_log', 'reviewer_feedback', 'manual', 'migration', 'agent')),
    project TEXT NOT NULL DEFAULT 'default',
    task_id TEXT,
    attempt INTEGER CHECK (attempt IS NULL OR attempt >= 0),
    log_stream TEXT,
    raw_excerpt TEXT NOT NULL DEFAULT '',
    recorded_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
) STRICT;

CREATE TABLE IF NOT EXISTS memory_update_lineage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    parent_memory_id TEXT REFERENCES memories(id) ON DELETE SET NULL,
    operation TEXT NOT NULL
        CHECK (operation IN ('create', 'update', 'supersede', 'merge', 'archive')),
    previous_version INTEGER CHECK (previous_version IS NULL OR previous_version >= 1),
    new_version INTEGER NOT NULL CHECK (new_version >= 1),
    previous_content TEXT,
    new_content TEXT NOT NULL CHECK (length(trim(new_content)) > 0),
    reason TEXT NOT NULL DEFAULT '',
    similarity_score REAL,
    actor TEXT NOT NULL DEFAULT 'memory_agent',
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
) STRICT;

CREATE INDEX IF NOT EXISTS idx_memories_project_status
    ON memories(project, status);
CREATE INDEX IF NOT EXISTS idx_memories_category
    ON memories(category);
CREATE INDEX IF NOT EXISTS idx_memories_updated_at
    ON memories(updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_memory_embeddings_memory_id
    ON memory_embeddings(memory_id);
CREATE INDEX IF NOT EXISTS idx_memory_embeddings_model
    ON memory_embeddings(model_name);

CREATE INDEX IF NOT EXISTS idx_memory_provenance_memory_id
    ON memory_provenance(memory_id);
CREATE INDEX IF NOT EXISTS idx_memory_provenance_project_task
    ON memory_provenance(project, task_id);

CREATE INDEX IF NOT EXISTS idx_memory_lineage_memory_version
    ON memory_update_lineage(memory_id, new_version);
CREATE INDEX IF NOT EXISTS idx_memory_lineage_parent_id
    ON memory_update_lineage(parent_memory_id);
"""

MIGRATION_002_UNIFIED_PLAN_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS plans (
    id TEXT PRIMARY KEY CHECK (length(trim(id)) > 0),
    project TEXT NOT NULL CHECK (length(trim(project)) > 0),
    title TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    status_values_json TEXT NOT NULL DEFAULT '["pending","in_progress","blocked","review","done"]'
        CHECK (json_valid(status_values_json)),
    source_path TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(metadata_json)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
) STRICT;

CREATE TABLE IF NOT EXISTS tasks (
    plan_id TEXT NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
    id TEXT NOT NULL CHECK (length(trim(id)) > 0),
    position INTEGER NOT NULL CHECK (position >= 0),
    title TEXT NOT NULL CHECK (length(trim(title)) > 0),
    phase TEXT NOT NULL DEFAULT 'backlog',
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'in_progress', 'blocked', 'review', 'done')),
    requirements_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(requirements_json)),
    context_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(context_json)),
    notes TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(metadata_json)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY (plan_id, id)
) STRICT;

CREATE TABLE IF NOT EXISTS task_dependencies (
    plan_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    depends_on_id TEXT NOT NULL CHECK (length(trim(depends_on_id)) > 0),
    dep_order INTEGER NOT NULL DEFAULT 0 CHECK (dep_order >= 0),
    PRIMARY KEY (plan_id, task_id, depends_on_id),
    FOREIGN KEY (plan_id, task_id) REFERENCES tasks(plan_id, id) ON DELETE CASCADE
) STRICT;

CREATE TABLE IF NOT EXISTS task_notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    author TEXT NOT NULL DEFAULT 'orchestrator',
    status_at_note TEXT,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    FOREIGN KEY (plan_id, task_id) REFERENCES tasks(plan_id, id) ON DELETE CASCADE
) STRICT;

CREATE TABLE IF NOT EXISTS plan_migration_provenance (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id TEXT NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
    task_id TEXT,
    source_file TEXT NOT NULL,
    source_kind TEXT NOT NULL
        CHECK (source_kind IN ('progress_json', 'task_json', 'done_task_json', 'cli', 'sync', 'export')),
    source_sha256 TEXT NOT NULL,
    records_migrated INTEGER NOT NULL DEFAULT 1 CHECK (records_migrated >= 0),
    details_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(details_json)),
    migrated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
) STRICT;

CREATE INDEX IF NOT EXISTS idx_tasks_plan_position
    ON tasks(plan_id, position ASC);
CREATE INDEX IF NOT EXISTS idx_tasks_plan_status
    ON tasks(plan_id, status, position ASC);
CREATE INDEX IF NOT EXISTS idx_task_deps_plan_task
    ON task_dependencies(plan_id, task_id, dep_order ASC);
CREATE INDEX IF NOT EXISTS idx_task_notes_plan_task
    ON task_notes(plan_id, task_id, id ASC);
CREATE INDEX IF NOT EXISTS idx_plan_migration_prov_plan
    ON plan_migration_provenance(plan_id, id ASC);
"""

MIGRATION_003_PROJECT_REGISTRY_SQL = """
CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY CHECK (length(trim(id)) > 0),
    name TEXT NOT NULL UNIQUE CHECK (length(trim(name)) > 0),
    path TEXT NOT NULL UNIQUE CHECK (length(trim(path)) > 0),
    description TEXT NOT NULL DEFAULT '',
    default_image TEXT NOT NULL DEFAULT 'agentic-pdm:latest',
    plan_id TEXT REFERENCES plans(id) ON DELETE SET NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(metadata_json)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
) STRICT;

CREATE INDEX IF NOT EXISTS idx_projects_name
    ON projects(name ASC);
"""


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
]


def register_builtin_migration(migration: SchemaMigration) -> None:
    """Register an additional built-in migration if its version is not yet registered."""
    existing_versions = {m.version for m in BUILTIN_MIGRATIONS}
    if migration.version in existing_versions:
        return
    BUILTIN_MIGRATIONS.append(migration)
    BUILTIN_MIGRATIONS.sort(key=lambda m: m.version)


def utc_now_iso() -> str:
    """Return UTC ISO-8601 timestamp with millisecond precision."""
    now = datetime.datetime.now(datetime.timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def pack_f32_vector(vector: Sequence[float]) -> tuple[bytes, float]:
    """Pack a sequence of floats into little-endian float32 bytes and compute L2 norm."""
    vals = [float(x) for x in vector]
    if not vals:
        raise ValueError("Embedding vector must be non-empty.")
    norm = math.sqrt(sum(v * v for v in vals))
    blob = struct.pack(f"<{len(vals)}f", *vals)
    return blob, norm


def unpack_f32_vector(blob: bytes) -> List[float]:
    """Unpack little-endian float32 bytes into a Python list of floats."""
    if len(blob) % 4 != 0:
        raise ValueError(f"Invalid float32 vector blob length: {len(blob)} bytes.")
    dim = len(blob) // 4
    return list(struct.unpack(f"<{dim}f", blob))


def resolve_default_db_path(
    repo_root: Optional[str | Path] = None,
    progress_file: Optional[str | Path] = None,
    db_path: Optional[str | Path] = None,
) -> str | Path:
    """Resolve the canonical SQLite database file path deterministically."""
    if db_path is not None:
        if str(db_path) == ":memory:":
            return ":memory:"
        return Path(db_path).resolve()

    env_db = os.getenv("AGENTIC_DB_PATH")
    if env_db:
        if env_db == ":memory:":
            return ":memory:"
        return Path(env_db).resolve()

    if progress_file is not None:
        p = Path(progress_file).resolve()
        return p.parent / DEFAULT_DB_FILENAME

    if repo_root is not None:
        return Path(repo_root).resolve() / "plan" / DEFAULT_DB_FILENAME

    return Path(__file__).resolve().parent.parent / "plan" / DEFAULT_DB_FILENAME


class SchemaMigrationError(RuntimeError):
    """Raised when a schema migration fails or exhibits a checksum mismatch."""


class OrchestratorStore:
    """Thread-safe primary SQLite store with deterministic bootstrap and migrations."""

    def __init__(
        self,
        db_path: Optional[str | Path] = None,
        migrations: Optional[Sequence[SchemaMigration]] = None,
        auto_bootstrap: bool = True,
        connection_hooks: Optional[List[Callable[[sqlite3.Connection], None]]] = None,
    ) -> None:
        resolved = resolve_default_db_path(db_path=db_path)
        self._is_memory = str(resolved) == ":memory:"
        self.db_path: str | Path = ":memory:" if self._is_memory else Path(resolved)
        self._migrations: List[SchemaMigration] = sorted(
            list(migrations) if migrations is not None else list(BUILTIN_MIGRATIONS),
            key=lambda m: m.version,
        )
        self._connection_hooks: List[Callable[[sqlite3.Connection], None]] = list(
            connection_hooks or []
        )
        self._lock = threading.RLock()
        self._memory_conn: Optional[sqlite3.Connection] = None

        if auto_bootstrap:
            self.bootstrap()

    def add_connection_hook(self, hook: Callable[[sqlite3.Connection], None]) -> None:
        """Register a hook invoked on every new SQLite connection (e.g. loading sqlite-vec)."""
        with self._lock:
            self._connection_hooks.append(hook)
            if self._memory_conn is not None:
                hook(self._memory_conn)

    def _configure_connection(self, conn: sqlite3.Connection) -> sqlite3.Connection:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        if not self._is_memory:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA temp_store = MEMORY;")
        for hook in self._connection_hooks:
            hook(conn)
        return conn

    def _open_raw_connection(self) -> sqlite3.Connection:
        if self._is_memory:
            if self._memory_conn is None:
                self._memory_conn = self._configure_connection(
                    sqlite3.connect(":memory:", check_same_thread=False)
                )
            return self._memory_conn

        assert isinstance(self.db_path, Path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, check_same_thread=False)
        return self._configure_connection(conn)

    @contextlib.contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        """Yield a configured SQLite connection; closes file connections on exit."""
        with self._lock:
            conn = self._open_raw_connection()
            try:
                yield conn
            finally:
                if not self._is_memory:
                    conn.close()

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Yield a connection wrapped in an atomic BEGIN IMMEDIATE / COMMIT / ROLLBACK block."""
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    def close(self) -> None:
        """Close persistent in-memory connection if open."""
        with self._lock:
            if self._memory_conn is not None:
                self._memory_conn.close()
                self._memory_conn = None

    def bootstrap(self) -> int:
        """Deterministically initialize database file, schema_migrations table, and pending migrations.

        Returns the resulting current schema version.
        """
        migrations = sorted(
            self._migrations if self._migrations else list(BUILTIN_MIGRATIONS),
            key=lambda m: m.version,
        )
        # Validate unique migration versions upfront
        seen_versions: set[int] = set()
        for m in migrations:
            if m.version in seen_versions:
                raise SchemaMigrationError(f"Duplicate migration version {m.version} ('{m.name}').")
            seen_versions.add(m.version)

        with self.connection() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    name TEXT NOT NULL UNIQUE,
                    checksum TEXT NOT NULL,
                    applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
                ) STRICT;
                """
            )
            conn.commit()

            applied_rows = conn.execute(
                "SELECT version, name, checksum FROM schema_migrations ORDER BY version ASC;"
            ).fetchall()
            applied_by_version = {int(r["version"]): dict(r) for r in applied_rows}

            for migration in migrations:
                existing = applied_by_version.get(migration.version)
                if existing is not None:
                    if existing["checksum"] != migration.checksum:
                        raise SchemaMigrationError(
                            f"Schema migration v{migration.version} ('{migration.name}') checksum mismatch: "
                            f"expected {existing['checksum']}, got {migration.checksum}."
                        )
                    continue

                # Execute each migration atomically inside an explicit transaction.
                # Avoid conn.executescript() because executescript issues an implicit COMMIT first.
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    for stmt in _split_sql_statements(migration.sql):
                        conn.execute(stmt)
                    if migration.post_hook is not None:
                        migration.post_hook(conn)
                    conn.execute(
                        """
                        INSERT INTO schema_migrations (version, name, checksum, applied_at)
                        VALUES (?, ?, ?, ?);
                        """,
                        (migration.version, migration.name, migration.checksum, utc_now_iso()),
                    )
                    conn.commit()
                except Exception as exc:
                    conn.rollback()
                    raise SchemaMigrationError(
                        f"Failed applying migration v{migration.version} ('{migration.name}'): {exc}"
                    ) from exc

        return self.get_schema_version()

    def sync_builtin_migrations(self) -> int:
        """Apply any newly registered built-in migrations onto an existing store."""
        with self._lock:
            existing_versions = {m.version for m in self._migrations}
            for bm in BUILTIN_MIGRATIONS:
                if bm.version not in existing_versions:
                    self._migrations.append(bm)
            self._migrations.sort(key=lambda m: m.version)
            return self.bootstrap()

    def get_schema_version(self) -> int:
        """Return the highest applied migration version (0 if none)."""
        with self.connection() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(version), 0) AS current_version FROM schema_migrations;"
            ).fetchone()
            return int(row["current_version"]) if row else 0

    def list_applied_migrations(self) -> List[Dict[str, Any]]:
        """Return all applied migrations ordered by version."""
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT version, name, checksum, applied_at FROM schema_migrations ORDER BY version ASC;"
            ).fetchall()
            return [dict(r) for r in rows]

    def list_tables(self) -> List[str]:
        """Return user-defined table names in the database."""
        with self.connection() as conn:
            rows = conn.execute(
                """
                SELECT name FROM sqlite_master
                WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
                ORDER BY name ASC;
                """
            ).fetchall()
            return [str(r["name"]) for r in rows]

    def list_indexes(self) -> List[str]:
        """Return explicit index names in the database."""
        with self.connection() as conn:
            rows = conn.execute(
                """
                SELECT name FROM sqlite_master
                WHERE type = 'index' AND name NOT LIKE 'sqlite_autoindex_%'
                ORDER BY name ASC;
                """
            ).fetchall()
            return [str(r["name"]) for r in rows]

    # ------------------------------------------------------------------
    # Canonical Memory CRUD, Embedding, Provenance, and Lineage Methods
    # ------------------------------------------------------------------

    def create_memory(
        self,
        content: str,
        *,
        memory_id: Optional[str] = None,
        project: str = "default",
        scope: str = "project",
        category: str = "discovery",
        summary: str = "",
        tags: Optional[Sequence[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        embedding: Optional[Sequence[float]] = None,
        model_name: str = "intfloat/e5-base-v2",
        quantization: str = "int8",
        provenance: Optional[Dict[str, Any]] = None,
        parent_memory_id: Optional[str] = None,
        reason: str = "Initial memory creation",
        actor: str = "memory_agent",
    ) -> Dict[str, Any]:
        """Atomically create a memory along with optional embedding, provenance, and lineage."""
        mid = memory_id or str(uuid.uuid4())
        now = utc_now_iso()
        tags_str = json.dumps(list(tags or []))
        meta_str = json.dumps(metadata or {})
        effective_summary = summary.strip() or content.strip()[:160]

        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO memories (
                    id, project, scope, category, content, summary,
                    tags_json, metadata_json, status, version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', 1, ?, ?);
                """,
                (
                    mid,
                    project,
                    scope,
                    category,
                    content,
                    effective_summary,
                    tags_str,
                    meta_str,
                    now,
                    now,
                ),
            )

            if embedding is not None:
                self._upsert_embedding_in_tx(
                    conn,
                    memory_id=mid,
                    vector=embedding,
                    model_name=model_name,
                    quantization=quantization,
                    now=now,
                )

            if provenance is not None:
                self._insert_provenance_in_tx(
                    conn,
                    memory_id=mid,
                    project=provenance.get("project", project),
                    source_type=provenance.get("source_type", "worker_log"),
                    task_id=provenance.get("task_id"),
                    attempt=provenance.get("attempt"),
                    log_stream=provenance.get("log_stream"),
                    raw_excerpt=provenance.get("raw_excerpt", ""),
                    recorded_at=now,
                )

            conn.execute(
                """
                INSERT INTO memory_update_lineage (
                    memory_id, parent_memory_id, operation, previous_version,
                    new_version, previous_content, new_content, reason,
                    similarity_score, actor, updated_at
                ) VALUES (?, ?, 'create', NULL, 1, NULL, ?, ?, NULL, ?, ?);
                """,
                (mid, parent_memory_id, content, reason, actor, now),
            )

        res = self.get_memory(mid)
        assert res is not None
        return res

    def update_memory(
        self,
        memory_id: str,
        *,
        content: Optional[str] = None,
        summary: Optional[str] = None,
        category: Optional[str] = None,
        tags: Optional[Sequence[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        status: Optional[str] = None,
        embedding: Optional[Sequence[float]] = None,
        model_name: str = "intfloat/e5-base-v2",
        quantization: str = "int8",
        provenance: Optional[Dict[str, Any]] = None,
        operation: str = "update",
        parent_memory_id: Optional[str] = None,
        reason: str = "",
        similarity_score: Optional[float] = None,
        actor: str = "memory_agent",
    ) -> Dict[str, Any]:
        """Atomically update a memory, increment its version, and record lineage + provenance."""
        now = utc_now_iso()
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM memories WHERE id = ?;", (memory_id,)).fetchone()
            if row is None:
                raise KeyError(f"Memory '{memory_id}' not found.")

            prev_version = int(row["version"])
            new_version = prev_version + 1
            prev_content = str(row["content"])
            next_content = content if content is not None else prev_content
            next_summary = (
                summary
                if summary is not None
                else (next_content.strip()[:160] if content is not None else str(row["summary"]))
            )
            next_category = category if category is not None else str(row["category"])
            next_tags = json.dumps(list(tags)) if tags is not None else str(row["tags_json"])
            next_meta = json.dumps(metadata) if metadata is not None else str(row["metadata_json"])
            next_status = status if status is not None else str(row["status"])

            conn.execute(
                """
                UPDATE memories
                SET content = ?,
                    summary = ?,
                    category = ?,
                    tags_json = ?,
                    metadata_json = ?,
                    status = ?,
                    version = ?,
                    updated_at = ?
                WHERE id = ?;
                """,
                (
                    next_content,
                    next_summary,
                    next_category,
                    next_tags,
                    next_meta,
                    next_status,
                    new_version,
                    now,
                    memory_id,
                ),
            )

            if embedding is not None:
                self._upsert_embedding_in_tx(
                    conn,
                    memory_id=memory_id,
                    vector=embedding,
                    model_name=model_name,
                    quantization=quantization,
                    now=now,
                )

            if provenance is not None:
                self._insert_provenance_in_tx(
                    conn,
                    memory_id=memory_id,
                    project=provenance.get("project", str(row["project"])),
                    source_type=provenance.get("source_type", "worker_log"),
                    task_id=provenance.get("task_id"),
                    attempt=provenance.get("attempt"),
                    log_stream=provenance.get("log_stream"),
                    raw_excerpt=provenance.get("raw_excerpt", ""),
                    recorded_at=now,
                )

            conn.execute(
                """
                INSERT INTO memory_update_lineage (
                    memory_id, parent_memory_id, operation, previous_version,
                    new_version, previous_content, new_content, reason,
                    similarity_score, actor, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    memory_id,
                    parent_memory_id,
                    operation,
                    prev_version,
                    new_version,
                    prev_content,
                    next_content,
                    reason,
                    similarity_score,
                    actor,
                    now,
                ),
            )

        res = self.get_memory(memory_id)
        assert res is not None
        return res

    def _upsert_embedding_in_tx(
        self,
        conn: sqlite3.Connection,
        *,
        memory_id: str,
        vector: Sequence[float],
        model_name: str,
        quantization: str,
        now: str,
    ) -> None:
        blob, norm = pack_f32_vector(vector)
        dims = len(vector)
        conn.execute(
            """
            INSERT INTO memory_embeddings (
                memory_id, model_name, quantization, dimensions, vector_blob, vector_norm, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(memory_id, model_name) DO UPDATE SET
                quantization = excluded.quantization,
                dimensions = excluded.dimensions,
                vector_blob = excluded.vector_blob,
                vector_norm = excluded.vector_norm,
                updated_at = excluded.updated_at;
            """,
            (memory_id, model_name, quantization, dims, blob, norm, now, now),
        )

    def upsert_embedding(
        self,
        memory_id: str,
        vector: Sequence[float],
        model_name: str = "intfloat/e5-base-v2",
        quantization: str = "int8",
    ) -> Dict[str, Any]:
        """Insert or update an embedding vector for a memory."""
        now = utc_now_iso()
        with self.transaction() as conn:
            self._upsert_embedding_in_tx(
                conn,
                memory_id=memory_id,
                vector=vector,
                model_name=model_name,
                quantization=quantization,
                now=now,
            )
        emb = self.get_embedding(memory_id, model_name=model_name)
        assert emb is not None
        return emb

    def get_embedding(
        self, memory_id: str, model_name: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """Retrieve an embedding record (with unpacked float vector) for a memory."""
        with self.connection() as conn:
            if model_name is not None:
                row = conn.execute(
                    "SELECT * FROM memory_embeddings WHERE memory_id = ? AND model_name = ?;",
                    (memory_id, model_name),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM memory_embeddings WHERE memory_id = ? ORDER BY id DESC LIMIT 1;",
                    (memory_id,),
                ).fetchone()
            if row is None:
                return None
            rec = dict(row)
            rec["vector"] = unpack_f32_vector(rec["vector_blob"])
            return rec

    def _insert_provenance_in_tx(
        self,
        conn: sqlite3.Connection,
        *,
        memory_id: str,
        project: str,
        source_type: str,
        task_id: Optional[str],
        attempt: Optional[int],
        log_stream: Optional[str],
        raw_excerpt: str,
        recorded_at: str,
    ) -> int:
        cur = conn.execute(
            """
            INSERT INTO memory_provenance (
                memory_id, source_type, project, task_id, attempt, log_stream, raw_excerpt, recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (memory_id, source_type, project, task_id, attempt, log_stream, raw_excerpt, recorded_at),
        )
        return int(cur.lastrowid or 0)

    def add_provenance(
        self,
        memory_id: str,
        *,
        source_type: str = "worker_log",
        project: str = "default",
        task_id: Optional[str] = None,
        attempt: Optional[int] = None,
        log_stream: Optional[str] = None,
        raw_excerpt: str = "",
    ) -> int:
        """Record an additional provenance event for an existing memory."""
        with self.transaction() as conn:
            return self._insert_provenance_in_tx(
                conn,
                memory_id=memory_id,
                project=project,
                source_type=source_type,
                task_id=task_id,
                attempt=attempt,
                log_stream=log_stream,
                raw_excerpt=raw_excerpt,
                recorded_at=utc_now_iso(),
            )

    def get_provenance(self, memory_id: str) -> List[Dict[str, Any]]:
        """List all provenance entries for a memory ordered chronologically."""
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM memory_provenance WHERE memory_id = ? ORDER BY id ASC;",
                (memory_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_lineage(self, memory_id: str) -> List[Dict[str, Any]]:
        """List the full update lineage history for a memory ordered by version."""
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM memory_update_lineage WHERE memory_id = ? ORDER BY id ASC;",
                (memory_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_memory(self, memory_id: str) -> Optional[Dict[str, Any]]:
        """Fetch a single memory record with decoded JSON fields."""
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM memories WHERE id = ?;", (memory_id,)).fetchone()
            if row is None:
                return None
            return _row_to_memory_dict(row)

    def delete_memory(self, memory_id: str) -> bool:
        """Delete a memory (cascading to embeddings, provenance, and lineage)."""
        with self.transaction() as conn:
            cur = conn.execute("DELETE FROM memories WHERE id = ?;", (memory_id,))
            return cur.rowcount > 0

    def list_memories(
        self,
        *,
        project: Optional[str] = None,
        status: Optional[str] = "active",
        category: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """Query memories filtered by project, status, and/or category."""
        clauses: List[str] = []
        params: List[Any] = []
        if project is not None:
            clauses.append("project = ?")
            params.append(project)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if category is not None:
            clauses.append("category = ?")
            params.append(category)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(int(limit))
        with self.connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM memories {where_sql} ORDER BY updated_at DESC, id ASC LIMIT ?;",
                params,
            ).fetchall()
            return [_row_to_memory_dict(r) for r in rows]


def _row_to_memory_dict(row: sqlite3.Row) -> Dict[str, Any]:
    data = dict(row)
    data["tags"] = json.loads(data.get("tags_json") or "[]")
    data["metadata"] = json.loads(data.get("metadata_json") or "{}")
    return data


def _split_sql_statements(sql: str) -> List[str]:
    """Split a SQL script into individual executable statements safely."""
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


def bootstrap_store(
    db_path: Optional[str | Path] = None,
    repo_root: Optional[str | Path] = None,
    progress_file: Optional[str | Path] = None,
) -> OrchestratorStore:
    """Deterministically initialize and bootstrap the primary SQLite store."""
    resolved = resolve_default_db_path(
        repo_root=repo_root,
        progress_file=progress_file,
        db_path=db_path,
    )
    return OrchestratorStore(db_path=resolved, auto_bootstrap=True)
