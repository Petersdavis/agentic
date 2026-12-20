## task manager

The task manager owns plans, tasks, ordering, and task validation.

### identity and scope

The authoritative contract is
[`docs/decisions/0005-canonical-task-identity-and-child-references.md`](docs/decisions/0005-canonical-task-identity-and-child-references.md).

- **`tasks.task_pk` is the canonical task identity** — an
  `INTEGER PRIMARY KEY AUTOINCREMENT` surrogate. It is never reused after a
  delete, and it is not the SQLite rowid of a table you may rebuild: `task_pk`
  is the value stored in every child row and in task payloads (`task_key`).
- **`tasks.task_id` is the human-facing label** (`task-001`, `task-014`). It is
  unique only *within a plan* (`UNIQUE (plan_id, task_id)`). Two plans owning a
  `task-001` each is legal and expected, so a label never identifies a task on
  its own.
- **`plan_id` is required context for every task operation** — read, write,
  lookup, status update, validate, and delete. A surrogate or a label is always
  resolved inside its `plan_id`, so a task from another plan is never reachable.
- **Child rows reference the parent by the surrogate.** `task_dependencies`
  (`task_pk`, `depends_on_pk`) and `task_notes` (`task_pk`) carry the surrogate
  and declare composite `(plan_id, task_pk) → tasks(plan_id, task_pk)`
  foreign keys with `ON DELETE CASCADE`, so deleting a task removes its
  dependency and note rows, and deleting the owning plan removes its tasks and
  their child rows. No child row names a task by label.
- **Columns that stay labels on purpose** (no foreign key, history only):
  `runs.task_id`, `memory_provenance.task_id`, and
  `plan_migration_provenance.task_id`. They must survive the task they name.

### plan completion

Completion is **derived, never stored** — there is no `plans.status` column.
Ask for it through the derived `plan_completion` view /
`PlanStore.plan_completion(plan_id)` (see
[`docs/decisions/0006-plan-completion-and-plan-scoped-artifact-names.md`](docs/decisions/0006-plan-completion-and-plan-scoped-artifact-names.md)):
`total_tasks`, per-status counts, and `is_complete`, where only `done` counts
as complete, a plan with zero tasks is **not** complete, and a status outside
the canonical set forces not-complete. A pending count is not completion.

### responsibilities

- create, update, reorder, replace, delete, and validate plans and tasks
- expose the active project task state
- provide deterministic task records for orchestration
- support debug SQL only when explicitly requested

### tools and commands

- SQLite-backed store access
  - use for plans, tasks, dependencies, and notes
  - keep [`schema.py`](src/storage/schema.py) in context when reading or writing task data
- direct SQL
  - use only for explicit debugging or repair operations
  - connections run with `PRAGMA foreign_keys = ON` and verified; a
    `PRAGMA foreign_keys = OFF` toggle belongs only to the migration runner
- task/plan inspection
  - use to summarize, reorder, or validate task state
  - `validate_plan` reports orphaned `task_dependencies` rows, orphaned
    `task_notes` rows, and plans whose `project` is not in the projects registry

### tool posture

- should stay focused on task/plan state
- should not reach into implementation details unless the request explicitly concerns planning data
