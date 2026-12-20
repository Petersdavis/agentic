# 0007 — `plans.project` becomes a foreign key to `projects(id)`

- **Status:** accepted
- **Date:** 2026-12-20
- **Scope:** agentic repository (`plans`, `projects`, `src/storage/schema.py`,
  `src/storage/task_store.py`, the rebuild migration)
- **Related:** `docs/decisions/0005-canonical-task-identity-and-child-references.md`,
  `docs/decisions/0006-plan-completion-and-plan-scoped-artifact-names.md`,
  `docs/decisions/0008-direct-sql-foreign-key-enforcement.md`,
  `docs/decisions/0003-project-context-env.md`,
  `docs/archive/orphaned-task-notes.md`, `src/storage/schema.py`,
  `src/storage/task_store.py`

## Context

`plans.project` is a bare string:

```sql
project TEXT NOT NULL CHECK (length(trim(project)) > 0)
```

It names a `projects.id`, and nothing in the database makes that true. The
registry `projects(id, name, path, plan_id, …)` is created by migration v3 and is
the authority on which projects exist, but the only check is in Python
(`docs/decisions/0003-project-context-env.md`: "the resolved value is validated
against the `projects` registry; an unknown id fails fast"). Any other writer
bypasses it.

The store does not even require a caller to supply a project:

- `PlanStore.upsert_plan` defaults the project to the plan id
  (`resolved_project = (project or plan_id)`);
- `PlanStore.upsert_task` auto-creates a missing plan with `project = plan_id`.

So a plan id derived from a name (`derive_plan_id`) that is not a registered
project produces a plan whose `project` names nothing, silently. The same class
of gap is what `docs/archive/orphaned-task-notes.md` documents from the other
direction: plan rows that were never persisted while child rows referred to them
by label. A reference that the database cannot check is a reference that
eventually points at the wrong thing, or at nothing.

There is also a structural consequence to weigh: `projects.plan_id` already
carries `REFERENCES plans(id) ON DELETE SET NULL`, so the two tables are
mutually referencing, and SQLite cannot add a foreign key to an existing table.

State of `db/agentic.db` at the time of this decision (read-only inspection,
2026-12-20): 2 plans (`agentic`, `vote_social`), 2 projects with those exact ids
and `projects.plan_id` pointing back at them, and **0** plans whose `project`
is missing from `projects`.

## Decision

**`plans.project` becomes a real foreign key to `projects(id)` with
`ON DELETE CASCADE`. The change is a table rebuild. Any plan whose `project`
does not exist in `projects` blocks the migration with an explicit, listed
error — no repair in place and no synthesized project rows.**

### The constraint

```sql
project TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE
```

- **`ON DELETE CASCADE`.** A project owns its plans, and the ownership tree is
  already cascading all the way down: `plans → tasks → task_notes` and
  `task_dependencies` (`docs/decisions/0005-canonical-task-identity-and-child-references.md`).
  Deleting a project therefore removes its plans, their tasks, and their notes
  and dependencies, and leaves no orphan plan behind. Verified against SQLite
  3.46.1 with the mutual reference in place: deleting the `agentic` project row
  removed its plan, its 1 task and its 1 note, left the `vote_social` rows
  untouched, and `PRAGMA foreign_key_check` returned zero rows.
- **`ON DELETE SET NULL` is not available:** `plans.project` is `NOT NULL`, and a
  plan with no project is exactly the state this decision forbids.
- **`ON DELETE RESTRICT` / `NO ACTION`** would refuse to delete a project while
  any plan names it, forcing a manual plan deletion before every project
  deletion. Rejected: the plans have no independent life without the project
  whose repository they plan work in.
- `plans.project` keeps its name (not `project_id`) and its
  `CHECK (length(trim(project)) > 0)`.

### Rebuild consequence

SQLite cannot add a foreign key to an existing table — there is no
`ALTER TABLE … ADD CONSTRAINT`, and `ALTER TABLE` cannot change a column's
constraints. The only route is a full table rebuild: create `plans_new` with the
constraint, copy the rows, `DROP TABLE plans`, `ALTER TABLE plans_new RENAME TO
plans`. (`plans` carries no explicit index today; the unique index behind
`PRIMARY KEY (id)` is an automatic `sqlite_autoindex`, which the rebuilt table
recreates on its own — so the rebuild creates no explicit index.) The applied
`MIGRATION_002_UNIFIED_PLAN_SCHEMA_SQL` must not be edited (migrations are
checksum-verified in `src/storage/migrations.py`), so this lands as a new
migration version.

The rebuild must run through the migration-runner exception decided in
`docs/decisions/0008-direct-sql-foreign-key-enforcement.md`
(`requires_foreign_keys_off`), because with `PRAGMA foreign_keys = ON` the
`DROP TABLE plans` step cascade-deletes every `tasks` row of every plan and then
every `task_notes` and `task_dependencies` row beneath them. That is not a
theory: with the pragma on, dropping a parent table in this schema removed all
child rows in a probe (child count 1 → 0); with the pragma off and the rebuild
performed inside one transaction, the child rows survived and the other tables'
`REFERENCES plans(id)` clauses were left intact (verified).

Ordering inside the migration: if the `plans` rebuild and the `tasks`,
`task_dependencies`, `task_notes` rebuilds of ADR 0005 share one migration,
`plans` is rebuilt **first**, so that `tasks.plan_id REFERENCES plans(id)` is
satisfied when the task rows are re-inserted. The migration ends with
`PRAGMA foreign_key_check` returning zero rows before it commits.

### Orphan-plan handling: block the migration

Before the rebuilt table is committed, the migration requires every
`plans.project` value to exist:

```sql
SELECT p.id AS plan_id, p.project AS project
FROM plans p
WHERE NOT EXISTS (SELECT 1 FROM projects WHERE projects.id = p.project)
ORDER BY p.id ASC;
```

- **If the query returns any row, the migration fails.** It raises
  `SchemaMigrationError` (`src/storage/migrations.py`) whose message lists every
  offending `(plan_id, project)` pair, one per line, and states what to do:
  register the missing project(s) in the `projects` registry (or correct the
  plan) and re-run the migration. The whole migration rolls back; nothing is
  changed, no row is rewritten, no row is deleted.
- The error is raised **before** any data is lost, so the database stays exactly
  at the previous schema version and the operation can be retried after the
  operator fixes the registry. The check is a guard, not a data change: it holds
  today (0 offending rows) and must keep holding.
- **Repair in place is rejected.** Rewriting `plans.project` to some existing
  project id would silently move a plan onto a different repository — the
  failure mode `docs/decisions/0003-project-context-env.md` was written to stop —
  and the migration cannot know which project was meant.
- **Synthesizing the missing project row is rejected.** `projects` requires
  `name TEXT NOT NULL UNIQUE` and `path TEXT NOT NULL UNIQUE`, and the database
  has no way to know a real filesystem path. A fabricated path would make
  `/project` and the worker container mount the wrong root; a blocked migration
  with a named pair costs the operator one `/project` registration and loses
  nothing.
- **No silent skip / partial migration.** A migration that leaves some plans
  without a valid project would leave the foreign key unenforced for those rows
  while the schema version claimed otherwise.

## Alternatives considered

- **Leave `plans.project` unconstrained and validate in Python only (status
  quo).** Rejected: `execute_sql`, ad-hoc scripts, and any future writer bypass
  the Python check, and the defaults in `upsert_plan`/`upsert_task` actively
  invent project ids from plan ids.
- **`ON DELETE SET NULL`.** Rejected: `plans.project` is `NOT NULL`; a plan with
  no project has no repository, no default image, and no branch base.
- **`ON DELETE RESTRICT` / `NO ACTION`.** Rejected: blocks project deletion
  behind manual plan cleanup with no benefit, since plans are owned by the
  project.
- **Repair orphan plans in place inside the migration.** Rejected: silently
  re-points a plan at a different repository.
- **Synthesize a `projects` row for every missing project id.** Rejected: needs an
  invented `path` (`NOT NULL UNIQUE`) that the database cannot know.
- **Drop the offending plans (and their tasks) during the migration.** Rejected:
  destructive, unreviewable, and unnecessary — a blocked migration is
  recoverable, deleted rows are not.
- **A trigger that validates `plans.project` instead of a foreign key.**
  Rejected: a trigger only fires on new writes, does nothing about existing rows,
  and is not what `PRAGMA foreign_key_check` inspects; the foreign key is the
  primitive the rest of the schema uses.
- **Rename the column to `project_id`.** Rejected: `plans.project`,
  `runs.project`, and `memory_provenance.project` all use `project`
  (`docs/decisions/0001-run-registry-contracts.md`, as amended 2026-12-20); one
  name across the schema costs nothing and a rename would touch every query and
  every role prompt for no integrity gain.

## Consequences

- **Insert order becomes significant.** Because `plans.project` now points at
  `projects.id` while `projects.plan_id` points back at `plans.id`, a new
  project + plan pair must be created in three steps:
  1. `INSERT INTO projects (id, …) VALUES (?, …)` with `plan_id` left `NULL`;
  2. `INSERT INTO plans (id, project, …) VALUES (?, ?, …)`;
  3. `UPDATE projects SET plan_id = ? WHERE id = ?`.
  Inserting the plan first now fails with `FOREIGN KEY constraint failed`
  (verified).
- **`PlanStore` must fail loudly, not with a raw driver error.**
  `upsert_plan` and `upsert_task` validate the project against `projects` before
  writing and raise an explicit error listing the valid project ids — the rule
  `docs/decisions/0003-project-context-env.md` already sets for tool calls —
  instead of surfacing `sqlite3.IntegrityError`. In particular `upsert_task`'s
  auto-created plan can no longer use `project = plan_id` unless that project is
  registered.
- A project with no plans remains legal (`projects.plan_id` is nullable, and the
  foreign key is on `plans.project`, not the other way round); deleting a plan
  still sets `projects.plan_id` to `NULL` via the existing
  `ON DELETE SET NULL`.
- `runs.project` stays unconstrained (`docs/decisions/0001-run-registry-contracts.md`,
  as amended 2026-12-20): a run may outlive the project row and records history.
  No foreign key is added there.
- The migration is a no-op data change on the current database (2 plans, 2
  matching projects). On any database where the guard fires, the schema version
  stays where it was until the operator registers the missing project.
- As with any rebuild, `ALTER TABLE plans_new RENAME TO plans` stores the table
  SQL with a quoted name (`CREATE TABLE "plans" …`); tests comparing DDL text must
  normalize quoting.
- Enforcement depends on connections running with `PRAGMA foreign_keys = ON` —
  see `docs/decisions/0008-direct-sql-foreign-key-enforcement.md`.
- Out of scope: the `tasks`/`task_notes`/`task_dependencies` rebuild (ADR 0005),
  plan completion (ADR 0006), plan-scoped artifact names (ADR 0006), the
  connection helper (ADR 0008), and any role-document change.
