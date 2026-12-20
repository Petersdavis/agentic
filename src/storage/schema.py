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

#: Task statuses that mean a task is complete. A plan is complete only when it
#: has at least one task and every task is in one of these statuses.
TASK_COMPLETE_STATUSES: tuple[str, ...] = ("done",)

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


def _sql_string_list(values: tuple[str, ...]) -> str:
    """Render a tuple of literals as a comma-separated SQL ``IN`` list."""
    return ", ".join(f"'{value}'" for value in values)


def _v6_table_ddl(table_name: str, columns_sql: str) -> str:
    """Render one rebuilt STRICT table of migration v6 under ``table_name``."""
    return f"CREATE TABLE {table_name} (\n{columns_sql}\n) STRICT;"


def _status_count_column(status: str) -> str:
    """Render the per-status count column of the ``plan_completion`` view."""
    return (
        f"    COALESCE(SUM(CASE WHEN t.status = '{status}' THEN 1 ELSE 0 END), 0)"
        f" AS {status}_count,"
    )


#: Column bodies of the tables rebuilt by migration v6
#: (docs/decisions/0005-canonical-task-identity-and-child-references.md and
#: docs/decisions/0007-plans-project-foreign-key.md). The bodies are shared by
#: the post-migration DDL constants below and by ``V6_MIGRATION_SQL``, which
#: wraps them in the temporary ``*_v6`` table names used during the rebuild.
_V6_PLANS_COLUMNS_SQL = """    id TEXT PRIMARY KEY CHECK (length(trim(id)) > 0),
    project TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE
        CHECK (length(trim(project)) > 0),
    title TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    status_values_json TEXT NOT NULL DEFAULT '["pending","in_progress","blocked","review","done"]'
        CHECK (json_valid(status_values_json)),
    source_path TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(metadata_json)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))"""

_V6_TASKS_COLUMNS_SQL = """    task_pk INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id TEXT NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
    task_id TEXT NOT NULL CHECK (length(trim(task_id)) > 0),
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
    UNIQUE (plan_id, task_id),
    UNIQUE (plan_id, task_pk)"""

_V6_TASK_DEPENDENCIES_COLUMNS_SQL = """    plan_id TEXT NOT NULL,
    task_pk INTEGER NOT NULL,
    depends_on_pk INTEGER NOT NULL,
    dep_order INTEGER NOT NULL DEFAULT 0 CHECK (dep_order >= 0),
    PRIMARY KEY (plan_id, task_pk, depends_on_pk),
    CHECK (task_pk <> depends_on_pk),
    FOREIGN KEY (plan_id, task_pk) REFERENCES tasks(plan_id, task_pk) ON DELETE CASCADE,
    FOREIGN KEY (plan_id, depends_on_pk) REFERENCES tasks(plan_id, task_pk) ON DELETE CASCADE"""

_V6_TASK_NOTES_COLUMNS_SQL = """    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id TEXT NOT NULL,
    task_pk INTEGER NOT NULL,
    author TEXT NOT NULL DEFAULT 'orchestrator',
    status_at_note TEXT,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    FOREIGN KEY (plan_id, task_pk) REFERENCES tasks(plan_id, task_pk) ON DELETE CASCADE"""

#: Post-v6 DDL of ``plans``: ``plans.project`` is a foreign key to
#: ``projects(id)`` with ``ON DELETE CASCADE``
#: (docs/decisions/0007-plans-project-foreign-key.md).
V6_PLANS_TABLE_DDL = _v6_table_ddl("plans", _V6_PLANS_COLUMNS_SQL)

#: Post-v6 DDL of ``tasks``: surrogate ``task_pk`` identity, ``task_id`` label
#: unique per plan (docs/decisions/0005-canonical-task-identity-and-child-references.md).
V6_TASKS_TABLE_DDL = _v6_table_ddl("tasks", _V6_TASKS_COLUMNS_SQL)

#: Post-v6 DDL of ``task_dependencies``: both ends of a dependency are composite
#: ``(plan_id, task_pk)`` foreign keys into ``tasks``.
V6_TASK_DEPENDENCIES_TABLE_DDL = _v6_table_ddl(
    "task_dependencies", _V6_TASK_DEPENDENCIES_COLUMNS_SQL
)

#: Post-v6 DDL of ``task_notes``: a note belongs to a task of its own plan.
V6_TASK_NOTES_TABLE_DDL = _v6_table_ddl("task_notes", _V6_TASK_NOTES_COLUMNS_SQL)

#: Indexes recreated for the tables rebuilt by migration v6. Names are
#: unchanged from v2; the child-table indexes name the surrogate columns.
V6_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_tasks_plan_position
    ON tasks(plan_id, position ASC);
CREATE INDEX IF NOT EXISTS idx_tasks_plan_status
    ON tasks(plan_id, status, position ASC);
CREATE INDEX IF NOT EXISTS idx_task_deps_plan_task
    ON task_dependencies(plan_id, task_pk, dep_order ASC);
CREATE INDEX IF NOT EXISTS idx_task_notes_plan_task
    ON task_notes(plan_id, task_pk, id ASC);
"""

#: Derived plan completion view, one row per plan
#: (docs/decisions/0006-plan-completion-and-plan-scoped-artifact-names.md).
#: The status columns and the completion rule are generated from
#: ``TASK_STATUSES`` and ``TASK_COMPLETE_STATUSES`` so those constants remain
#: the only place the status sets are written down.
_PLAN_COMPLETION_STATUS_COUNT_SQL = "\n".join(
    _status_count_column(status) for status in TASK_STATUSES
)

PLAN_COMPLETION_VIEW_SQL = f"""
CREATE VIEW plan_completion AS
SELECT
    p.id AS plan_id,
    COUNT(t.task_pk) AS task_count,
{_PLAN_COMPLETION_STATUS_COUNT_SQL}
    COALESCE(SUM(CASE WHEN t.task_pk IS NOT NULL
                       AND (t.status IS NULL OR t.status NOT IN
                            ({_sql_string_list(TASK_STATUSES)}))
                  THEN 1 ELSE 0 END), 0) AS other_count,
    CASE WHEN COUNT(t.task_pk) > 0
          AND COALESCE(SUM(CASE WHEN t.status IN
                                ({_sql_string_list(TASK_COMPLETE_STATUSES)})
                           THEN 1 ELSE 0 END), 0) = COUNT(t.task_pk)
          AND COALESCE(SUM(CASE WHEN t.task_pk IS NOT NULL
                                 AND (t.status IS NULL OR t.status NOT IN
                                      ({_sql_string_list(TASK_STATUSES)}))
                            THEN 1 ELSE 0 END), 0) = 0
         THEN 1 ELSE 0 END AS is_complete
FROM plans p
LEFT JOIN tasks t ON t.plan_id = p.id
GROUP BY p.id;
"""

#: Migration v6: rebuild ``plans`` around the ``plans.project`` foreign key,
#: rebuild ``tasks`` around the surrogate ``task_pk`` identity, rewrite the
#: child tables through a ``(plan_id, label)`` -> surrogate mapping, recreate
#: the indexes, and add the derived ``plan_completion`` view.
#:
#: The migration must run with ``PRAGMA foreign_keys`` disabled outside the
#: transaction (``docs/decisions/0008-direct-sql-foreign-key-enforcement.md``),
#: otherwise ``DROP TABLE`` cascade-deletes the child rows. Every copy step is
#: guarded by a table whose ``CHECK`` constraint fails when a source row could
#: not be mapped, so an unmappable child row aborts the migration instead of
#: being dropped.
V6_MIGRATION_SQL = f"""
{_v6_table_ddl("plans_v6", _V6_PLANS_COLUMNS_SQL)}

INSERT INTO plans_v6 (
    id, project, title, description, status_values_json, source_path,
    metadata_json, created_at, updated_at
)
SELECT
    id, project, title, description, status_values_json, source_path,
    metadata_json, created_at, updated_at
FROM plans;

DROP TABLE plans;

ALTER TABLE plans_v6 RENAME TO plans;

{_v6_table_ddl("tasks_v6", _V6_TASKS_COLUMNS_SQL)}

INSERT INTO tasks_v6 (
    plan_id, task_id, position, title, phase, status, requirements_json,
    context_json, notes, metadata_json, created_at, updated_at
)
SELECT
    plan_id, id, position, title, phase, status, requirements_json,
    context_json, notes, metadata_json, created_at, updated_at
FROM tasks
ORDER BY plan_id ASC, position ASC, id ASC;

CREATE TABLE _v6_task_identity_map (
    plan_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    task_pk INTEGER NOT NULL,
    PRIMARY KEY (plan_id, task_id)
) STRICT;

INSERT INTO _v6_task_identity_map (plan_id, task_id, task_pk)
SELECT plan_id, task_id, task_pk FROM tasks_v6;

CREATE TABLE _v6_guard_tasks_preserved (
    unmapped_rows INTEGER NOT NULL,
    CONSTRAINT tasks_fully_preserved CHECK (unmapped_rows = 0)
) STRICT;

INSERT INTO _v6_guard_tasks_preserved (unmapped_rows)
SELECT (SELECT COUNT(*) FROM tasks) - (SELECT COUNT(*) FROM tasks_v6);

{_v6_table_ddl("task_dependencies_v6", _V6_TASK_DEPENDENCIES_COLUMNS_SQL)}

INSERT INTO task_dependencies_v6 (plan_id, task_pk, depends_on_pk, dep_order)
SELECT d.plan_id, m.task_pk, dm.task_pk, d.dep_order
FROM task_dependencies d
JOIN _v6_task_identity_map m
    ON m.plan_id = d.plan_id AND m.task_id = d.task_id
JOIN _v6_task_identity_map dm
    ON dm.plan_id = d.plan_id AND dm.task_id = d.depends_on_id;

CREATE TABLE _v6_guard_task_dependencies_preserved (
    unmapped_rows INTEGER NOT NULL,
    CONSTRAINT task_dependencies_fully_mapped CHECK (unmapped_rows = 0)
) STRICT;

INSERT INTO _v6_guard_task_dependencies_preserved (unmapped_rows)
SELECT (SELECT COUNT(*) FROM task_dependencies)
     - (SELECT COUNT(*) FROM task_dependencies_v6);

{_v6_table_ddl("task_notes_v6", _V6_TASK_NOTES_COLUMNS_SQL)}

INSERT INTO task_notes_v6 (
    id, plan_id, task_pk, author, status_at_note, content, created_at
)
SELECT n.id, n.plan_id, m.task_pk, n.author, n.status_at_note, n.content, n.created_at
FROM task_notes n
JOIN _v6_task_identity_map m
    ON m.plan_id = n.plan_id AND m.task_id = n.task_id;

CREATE TABLE _v6_guard_task_notes_preserved (
    unmapped_rows INTEGER NOT NULL,
    CONSTRAINT task_notes_fully_mapped CHECK (unmapped_rows = 0)
) STRICT;

INSERT INTO _v6_guard_task_notes_preserved (unmapped_rows)
SELECT (SELECT COUNT(*) FROM task_notes) - (SELECT COUNT(*) FROM task_notes_v6);

DROP TABLE task_dependencies;

DROP TABLE task_notes;

DROP TABLE tasks;

ALTER TABLE tasks_v6 RENAME TO tasks;

ALTER TABLE task_dependencies_v6 RENAME TO task_dependencies;

ALTER TABLE task_notes_v6 RENAME TO task_notes;

DROP TABLE _v6_task_identity_map;

DROP TABLE _v6_guard_tasks_preserved;

DROP TABLE _v6_guard_task_dependencies_preserved;

DROP TABLE _v6_guard_task_notes_preserved;

{V6_INDEX_SQL}
{PLAN_COMPLETION_VIEW_SQL}
"""

#: Ordered DDL payloads keyed by migration version.
MIGRATION_SQL_BY_VERSION: dict[int, str] = {
    1: MIGRATION_001_CORE_MEMORY_SQL,
    2: MIGRATION_002_UNIFIED_PLAN_SCHEMA_SQL,
    3: MIGRATION_003_PROJECT_REGISTRY_SQL,
    4: MIGRATION_004_EMBEDDING_QUANTIZATION_FLOAT32_SQL,
    5: MIGRATION_005_RUNS_AND_RUN_EVENTS_SQL,
    6: V6_MIGRATION_SQL,
}
