# 0005 — Canonical task identity and child-table references

- **Status:** accepted
- **Date:** 2026-12-20
- **Scope:** agentic repository (`tasks`, `task_dependencies`, `task_notes`,
  `src/storage/schema.py`, `src/storage/task_store.py`, the rebuild migration)
- **Related:** `docs/decisions/0006-plan-completion-and-plan-scoped-artifact-names.md`,
  `docs/decisions/0007-plans-project-foreign-key.md`,
  `docs/decisions/0008-direct-sql-foreign-key-enforcement.md`,
  `docs/decisions/0001-run-registry-contracts.md`,
  `docs/archive/orphaned-task-notes.md`, `src/storage/schema.py`,
  `src/storage/task_store.py`

## Context

A task has no identity of its own. `tasks` is keyed `PRIMARY KEY (plan_id, id)`
where `id` is the human-facing label (`task-001`, `task-014`), so the label is
unique only *within* a plan, and both child tables name their parent by that
label pair:

- `task_dependencies` — `PRIMARY KEY (plan_id, task_id, depends_on_id)` with
  `FOREIGN KEY (plan_id, task_id) REFERENCES tasks(plan_id, id) ON DELETE CASCADE`;
  `depends_on_id` has **no** foreign key at all, so a dependency may name a task
  that does not exist.
- `task_notes` — `FOREIGN KEY (plan_id, task_id) REFERENCES tasks(plan_id, id)
  ON DELETE CASCADE`; rows are attached purely by label.

`docs/archive/orphaned-task-notes.md` records what that costs. Six `task_notes`
rows authored by `task_groomer` for two plans that were **never persisted as plan
rows** (`vote_social` identity-oauth plan, 2026-12-18; the first run-observability
grooming pass, 2026-12-19) attached themselves to the `vote_social` tasks that
happened to carry the same labels — `task-001`, `task-002`, `task-004` exist in
both `agentic` and `vote_social`. Nothing in the schema could reject the write:
the note's `(plan_id, task_id)` pair matched a row, just not the intended one.
The six rows were deleted from `db/agentic.db` on 2026-12-20 and their content is
preserved in that archive file only.

The same gap exists for cross-plan references: a dependency row in plan
`agentic` may name a `depends_on_id` that only exists in `vote_social`, because
`depends_on_id` carries no foreign key and `plan_id` is not part of any constraint
on it.

State of `db/agentic.db` at the time of this decision (read-only inspection,
2026-12-20): 2 plans (`agentic`, `vote_social`), 31 task rows, 66
`task_dependencies` rows of which 0 dangle, 68 `task_notes` rows of which 0 are
orphaned since the deletion, no duplicate label within a plan, and 0
self-dependencies. So the tightening below is a structural guard, not a data
cleanup job.

`docs/decisions/0001-run-registry-contracts.md` was amended on 2026-12-20 for the
shipped `runs` / `run_events` design, including that `runs.task_id` is a label
with no foreign key. That amendment is not reopened here.

## Decision

**Every `tasks` row is identified by a surrogate `task_pk INTEGER PRIMARY KEY
AUTOINCREMENT`. The human-facing label moves to `tasks.task_id TEXT NOT NULL`
with `UNIQUE (plan_id, task_id)`. Both child tables stop naming the parent by
label and reference the surrogate through a composite `(plan_id, task_pk)`
foreign key backed by `UNIQUE (plan_id, task_pk)` on `tasks`, with
`ON DELETE CASCADE`.**

### Columns and constraints

| Object | Definition | Meaning |
|---|---|---|
| `tasks.task_pk` | `INTEGER PRIMARY KEY AUTOINCREMENT` | the canonical task identity |
| `tasks.task_id` | `TEXT NOT NULL CHECK (length(trim(task_id)) > 0)` | the label; renamed from `tasks.id` |
| `UNIQUE (plan_id, task_id)` | table constraint on `tasks` | the label is unique **per plan** |
| `UNIQUE (plan_id, task_pk)` | table constraint on `tasks` | the parent key the child foreign keys reference |
| `task_dependencies.task_pk` | `INTEGER NOT NULL` | renamed from `task_dependencies.task_id` |
| `task_dependencies.depends_on_pk` | `INTEGER NOT NULL` | renamed from `task_dependencies.depends_on_id` |
| `task_notes.task_pk` | `INTEGER NOT NULL` | renamed from `task_notes.task_id` |
| `task_dependencies` FKs | `FOREIGN KEY (plan_id, task_pk) REFERENCES tasks(plan_id, task_pk) ON DELETE CASCADE`, `FOREIGN KEY (plan_id, depends_on_pk) REFERENCES tasks(plan_id, task_pk) ON DELETE CASCADE` | both ends of a dependency are real tasks in the same plan |
| `task_notes` FK | `FOREIGN KEY (plan_id, task_pk) REFERENCES tasks(plan_id, task_pk) ON DELETE CASCADE` | a note belongs to a real task in its own plan |

- `AUTOINCREMENT`, not a bare `INTEGER PRIMARY KEY`: a deleted task's `task_pk`
  is never reused, so a stale reference in a log, run row, or note payload can
  never silently re-point at a different task. `task_pk` values are therefore
  **non-contiguous** and are identity only — `tasks.position` is what orders a
  plan (`ON CONFLICT(plan_id, task_id) DO UPDATE` consumes a sequence value on
  every upsert; verified, `sqlite_sequence` reached 2 after two upserts of the
  same task, whose `task_pk` stayed 1).
- `ON DELETE CASCADE` on both dependency clauses means deleting a task removes
  the dependency rows where it is the dependent **and** where it is the
  dependency, and leaves no row pointing at a missing `task_pk`.
- `task_dependencies` gains `CHECK (task_pk <> depends_on_pk)`: a task cannot
  depend on itself (0 such rows exist today).
- `task_notes.status_at_note` stays `TEXT` with no `CHECK`: it is history.

### Child references are composite, not single-column

The child foreign keys are **composite `(plan_id, task_pk)` references to
`tasks(plan_id, task_pk)`**, not single-column references to
`tasks(task_pk)`. The required parent key is `UNIQUE (plan_id, task_pk)` on
`tasks`.

A single-column `task_pk` foreign key would still allow a `task_notes` row that
carries `plan_id = 'agentic'` to point at a task row owned by `vote_social` —
a row that is internally inconsistent, and exactly the cross-plan misattachment
class that produced the six archived notes. With the composite key the pair is
checked as a unit: a note or dependency can only reference a task **in its own
plan**, and `plan_id` in the child tables stops being a decorative copy. The
cost is one extra `UNIQUE` on `tasks` and one extra column per foreign key (both
child tables already carry `plan_id`).

### Post-change DDL sketch

The three tables after the change; the migration copies existing rows into
these shapes (see *Migration consequence*).

```sql
CREATE TABLE tasks (
    task_pk INTEGER PRIMARY KEY AUTOINCREMENT,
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
    UNIQUE (plan_id, task_pk)
) STRICT;

CREATE TABLE task_dependencies (
    plan_id TEXT NOT NULL,
    task_pk INTEGER NOT NULL,
    depends_on_pk INTEGER NOT NULL,
    dep_order INTEGER NOT NULL DEFAULT 0 CHECK (dep_order >= 0),
    PRIMARY KEY (plan_id, task_pk, depends_on_pk),
    CHECK (task_pk <> depends_on_pk),
    FOREIGN KEY (plan_id, task_pk) REFERENCES tasks(plan_id, task_pk) ON DELETE CASCADE,
    FOREIGN KEY (plan_id, depends_on_pk) REFERENCES tasks(plan_id, task_pk) ON DELETE CASCADE
) STRICT;

CREATE TABLE task_notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id TEXT NOT NULL,
    task_pk INTEGER NOT NULL,
    author TEXT NOT NULL DEFAULT 'orchestrator',
    status_at_note TEXT,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    FOREIGN KEY (plan_id, task_pk) REFERENCES tasks(plan_id, task_pk) ON DELETE CASCADE
) STRICT;

CREATE INDEX IF NOT EXISTS idx_tasks_plan_position
    ON tasks(plan_id, position ASC);
CREATE INDEX IF NOT EXISTS idx_tasks_plan_status
    ON tasks(plan_id, status, position ASC);
CREATE INDEX IF NOT EXISTS idx_task_deps_plan_task
    ON task_dependencies(plan_id, task_pk, dep_order ASC);
CREATE INDEX IF NOT EXISTS idx_task_notes_plan_task
    ON task_notes(plan_id, task_pk, id ASC);
```

Index names are unchanged; only the columns of `idx_task_deps_plan_task` and
`idx_task_notes_plan_task` are renamed.

### Label semantics and the rename consequence

- `tasks.task_id` is the **label**: `task-001`, `task-014`. It is unique per
  plan, never globally. Two plans owning a `task-001` each is legal and expected
  — the archive file documents `task-001`, `task-002`, `task-004` in both
  `agentic` and `vote_social`.
- **SQL rename:** `tasks.id` → `tasks.task_id`. Every statement in
  `src/storage/task_store.py` that names the label column must change:
  `WHERE plan_id = ? AND id = ?` (becomes `WHERE plan_id = ? AND task_id = ?`),
  `ON CONFLICT(plan_id, id)` (becomes `ON CONFLICT(plan_id, task_id)`), and
  `ORDER BY position ASC, id ASC` (becomes
  `ORDER BY position ASC, task_id ASC`).
- **The Python and payload contract does not change.** `PlanStore` method
  parameters are already named `task_id`, task dictionaries keep `"id"` as the
  label key and `depends_on` keeps a list of labels; `"task_pk"` is added to the
  dictionary as the identity. The JSON `{"task": {...}}` payload that every role
  reads (`worker`, `reviewer`, `merge`) is untouched.
- **Child tables carry no label.** `task_notes` and `task_dependencies` hold
  `task_pk` only; readers that want the label join `tasks` on
  `(plan_id, task_pk)`. `PlanStore.get_task_notes_history(plan_id, task_id)`
  resolves the label to `task_pk` first and orders by `task_notes.id ASC`.
- **Columns deliberately left as labels, with no foreign key:**
  `runs.task_id` (`docs/decisions/0001-run-registry-contracts.md`),
  `memory_provenance.task_id`, and `plan_migration_provenance.task_id`. They
  record history (a run, a memory's provenance, a migrated source record) and
  must survive the task they name. Because `runs` has no `plan_id` column, a
  `runs.task_id` resolves to a task only together with the plan id from run
  context (`AGENTIC_PLAN_ID`, `docs/decisions/0003-project-context-env.md`);
  adding `plan_id` to `runs` is out of scope here.

### How this accounts for the deleted rows and the ADR 0001 amendment

- The six orphaned `task_notes` rows stay deleted. They are **not** re-inserted
  by the migration and nothing here re-scopes that cleanup; the archive file
  remains the only copy of their content.
- Under this contract those rows could not exist: a note insert must match an
  existing `(plan_id, task_pk)` pair, so a note groomed for a plan that was never
  persisted fails at insert (`FOREIGN KEY constraint failed`) instead of
  attaching to a same-labelled task in another plan. Cross-plan attachment is
  rejected the same way (verified against SQLite 3.46.1: a `(plan_id, task_pk)`
  pair from another plan is refused, and deleting the parent task cascades to
  the child row).
- The ADR 0001 amendment already fixed `runs` as a header table with an
  unconstrained `task_id` label and no `plan_id`. This decision does not change
  that: it keeps the label concept, names it `tasks.task_id` so the run column's
  values have an unambiguous home, and adds no foreign key to `runs`.

### Migration consequence

- SQLite cannot add a foreign key, add a `UNIQUE`, or change a primary key on an
  existing table. `tasks`, `task_dependencies`, and `task_notes` must be
  **rebuilt** (create the new table, copy, drop the old one, rename) inside one
  migration. The applied `MIGRATION_002_UNIFIED_PLAN_SCHEMA_SQL` in
  `src/storage/schema.py` must not be edited — migrations are checksum-verified
  (`src/storage/migrations.py`), so the change is a new migration version.
- The rebuild must run through the migration-runner exception in
  `docs/decisions/0008-direct-sql-foreign-key-enforcement.md`
  (`requires_foreign_keys_off`). With `PRAGMA foreign_keys = ON`, `DROP TABLE
  tasks` cascade-deletes every `task_notes` and `task_dependencies` row —
  verified: a child count of 1 became 0 on the drop — so a rebuild with the
  pragma on would destroy the 68 notes and 66 dependency rows.
- Data mapping is unambiguous because the old key `(plan_id, id)` is unique:
  insert the new `tasks` rows ordered by `plan_id ASC, position ASC, task_id ASC`
  (so `task_pk` follows the existing reading order), then insert each child row
  by joining the old child row to the old `tasks` row on `(plan_id, task_id)`
  and taking the new `task_pk` (and, for `depends_on_pk`, the `task_pk` of the
  old `depends_on_id` in the same plan).
- The migration must finish with `PRAGMA foreign_key_check` returning zero rows
  before it commits; a non-empty result rolls the migration back with
  `SchemaMigrationError`.

## Alternatives considered

- **Keep `PRIMARY KEY (plan_id, id)` and only add the missing foreign key on
  `depends_on_id`.** Rejected: the composite natural key is what let a note for a
  never-persisted plan attach to a same-labelled task in another plan; the
  label pair must stop being the thing children point at.
- **Single-column foreign key `task_pk INTEGER REFERENCES tasks(task_pk)` with
  no `plan_id`.** Rejected: allows a child row in one plan to reference a task in
  another. The child tables already carry `plan_id`, so the composite costs one
  `UNIQUE (plan_id, task_pk)` on `tasks` and closes the hole.
- **Globally unique labels (`agentic-task-001`).** Rejected: rewrites every label
  in every plan, note, run row, archive entry, and role prompt, and breaks the
  label vocabulary the run registry (`runs.task_id`), the archive file, and the
  role prompts already use — `task-001`, `task-003a`,
  `develop-pgvector-schema`, `verify-oauth-identity`.
- **Denormalize the label into the child tables alongside `task_pk`.** Rejected:
  two sources of truth for one fact; a label change or a re-groom leaves stale
  copies — the failure mode being fixed.
- **Name the surrogate `id` and keep the label in `task_id`.** Rejected: `id`
  already means *the label* in every task dictionary and role payload, so an
  `INTEGER` column named `id` would silently change the meaning of the most-read
  name in the schema. `task_pk` cannot be misread.
- **`INTEGER PRIMARY KEY` without `AUTOINCREMENT`.** Rejected: rowids are reused
  after a delete, so an old `task_pk` in a log or run row could later name a
  different task.

## Consequences

- `src/storage/schema.py` gains a new migration version that rebuilds the three
  tables and recreates the indexes above; `TASK_STATUSES` is unchanged.
- `src/storage/task_store.py` SQL is updated for the `task_id` rename and for
  `task_pk` / `depends_on_pk`; `_hydrate` emits `"task_pk"` next to `"id"`, and
  dependency lists are assembled by joining `task_dependencies` on
  `(plan_id, task_pk)` and mapping back to labels.
- `validate_plan`'s "missing dependency" warning becomes unreachable through the
  API (the foreign key rejects the write); the friendly validation stays.
- After a rebuild, `ALTER TABLE ... RENAME TO tasks` stores the schema with the
  table name quoted (`CREATE TABLE "tasks" ...`). Tests that compare DDL text
  must normalize quoting rather than expect the sketch above byte-for-byte.
- The composite foreign keys are only enforced on connections opened with
  `PRAGMA foreign_keys = ON`; that is the subject of
  `docs/decisions/0008-direct-sql-foreign-key-enforcement.md` and is a
  prerequisite for this decision to have any effect.
- Plan completion is **not** stored on `plans` or `tasks` here; it is derived in
  `docs/decisions/0006-plan-completion-and-plan-scoped-artifact-names.md`.
- Out of scope: the `plans.project` foreign key
  (`docs/decisions/0007-plans-project-foreign-key.md`), the enforced connection
  helper (0008), plan-scoped worktree/branch names (0006), the role documents,
  and any re-scoping of the deleted orphan rows or the ADR 0001 amendment.
