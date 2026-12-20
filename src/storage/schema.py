"""SQLite schema definitions for the agentic orchestrator.

This module owns the canonical DDL for every table described in
``docs/SPEC.md``. Migration *mechanics* (versioning, checksums, atomic
application) live in :mod:`storage.migrations`, and connection/bootstrap
handling lives in :mod:`storage.sqlite`.

Keeping the SQL statements as plain module constants keeps this module free
of runtime dependencies so it can be imported from role prompts, tests, and
migration tooling alike.
"""

from __future__ import annotations

#: Default database filename when no explicit path is configured.
DEFAULT_DB_FILENAME = "orchestrator.db"

#: Default database file location relative to the repository root.
DEFAULT_DB_RELATIVE_PATH = "db/agentic.db"

#: Memory types supported for memory-type targeting.
MEMORY_TYPES: tuple[str, ...] = ("file", "folder", "task", "project", "general")

#: Memory lifecycle statuses. Anything other than ``active`` is considered
#: stale and is excluded from retrieval unless stale memories are requested.
MEMORY_STATUSES: tuple[str, ...] = ("active", "superseded", "archived")

#: Canonical task statuses used by plans and tasks.
TASK_STATUSES: tuple[str, ...] = (
    "pending",
    "in_progress",
    "blocked",
    "review",
    "done",
)

#: Tables that must exist after all built-in migrations have been applied.
EXPECTED_TABLES: tuple[str, ...] = (
    "memories",
    "memory_embeddings",
    "memory_provenance",
    "memory_update_lineage",
    "plans",
    "tasks",
    "task_dependencies",
    "task_notes",
    "plan_migration_provenance",
    "projects",
    "runs",
    "run_events",
    "schema_migrations",
)


MIGRATION_001_CORE_MEMORY_SQL = """
CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY,
    project TEXT NOT NULL DEFAULT 'default' CHECK (length(trim(project)) > 0),
    memory_type TEXT NOT NULL DEFAULT 'general'
        CHECK (memory_type IN ('file', 'folder', 'task', 'project', 'general')),
    scope TEXT NOT NULL DEFAULT 'project'
        CHECK (scope IN ('global', 'project', 'task')),
    category TEXT NOT NULL DEFAULT 'discovery'
        CHECK (category IN (
            'discovery', 'architecture', 'convention', 'gotcha',
            'dependency', 'test', 'file', 'folder', 'task', 'general'
        )),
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
        CHECK (source_type IN (
            'worker_log', 'orchestrator_log', 'reviewer_feedback',
            'manual', 'migration', 'agent'
        )),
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
CREATE INDEX IF NOT EXISTS idx_memories_project_type
    ON memories(project, memory_type, status);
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
        CHECK (source_kind IN (
            'progress_json', 'task_json', 'done_task_json', 'cli', 'sync', 'export'
        )),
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


MIGRATION_004_EMBEDDING_QUANTIZATION_FLOAT32_SQL = """
CREATE TABLE memory_embeddings_float32 (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    model_name TEXT NOT NULL CHECK (length(trim(model_name)) > 0),
    quantization TEXT NOT NULL DEFAULT 'float32' CHECK (length(trim(quantization)) > 0),
    dimensions INTEGER NOT NULL CHECK (dimensions > 0),
    vector_blob BLOB NOT NULL CHECK (length(vector_blob) = dimensions * 4),
    vector_norm REAL NOT NULL DEFAULT 1.0 CHECK (vector_norm >= 0.0),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (memory_id, model_name)
) STRICT;

INSERT INTO memory_embeddings_float32 (
    id, memory_id, model_name, quantization, dimensions,
    vector_blob, vector_norm, created_at, updated_at
)
SELECT
    id, memory_id, model_name,
    CASE WHEN quantization = 'float32' THEN quantization ELSE 'float32' END,
    dimensions, vector_blob, vector_norm, created_at, updated_at
FROM memory_embeddings;

DROP TABLE memory_embeddings;

ALTER TABLE memory_embeddings_float32 RENAME TO memory_embeddings;

CREATE INDEX IF NOT EXISTS idx_memory_embeddings_memory_id
    ON memory_embeddings(memory_id);
CREATE INDEX IF NOT EXISTS idx_memory_embeddings_model
    ON memory_embeddings(model_name);
"""

MIGRATION_005_RUNS_AND_RUN_EVENTS_SQL = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    parent_run_id TEXT NULL,
    role TEXT NOT NULL,
    pipeline TEXT NULL,
    task_id TEXT NULL,
    attempt INTEGER NULL,
    status TEXT NOT NULL
        CHECK (status IN ('running', 'succeeded', 'failed', 'cancelled')),
    started_at TEXT NOT NULL,
    ended_at TEXT NULL,
    pid INTEGER NULL,
    host TEXT NULL,
    project TEXT NULL,
    conversation_id TEXT NULL,
    workspace TEXT NULL,
    branch TEXT NULL,
    model TEXT NULL,
    prompt TEXT NULL,
    output TEXT NULL,
    error TEXT NULL,
    tokens INTEGER NULL,
    metadata TEXT NULL
) STRICT;

CREATE TABLE IF NOT EXISTS run_events (
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    PRIMARY KEY (run_id, seq)
) STRICT;
"""

#: Ordered DDL payloads keyed by migration version.
MIGRATION_SQL_BY_VERSION: dict[int, str] = {
    1: MIGRATION_001_CORE_MEMORY_SQL,
    2: MIGRATION_002_UNIFIED_PLAN_SCHEMA_SQL,
    3: MIGRATION_003_PROJECT_REGISTRY_SQL,
    4: MIGRATION_004_EMBEDDING_QUANTIZATION_FLOAT32_SQL,
    5: MIGRATION_005_RUNS_AND_RUN_EVENTS_SQL,
}
