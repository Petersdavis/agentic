# 0006 — Derived plan completion and plan-scoped artifact names

- **Status:** accepted
- **Date:** 2026-12-20
- **Scope:** agentic repository (`plans`/`tasks` read path, the completion view,
  `src/storage/schema.py`, `src/storage/task_store.py`, orchestrator worktree and
  branch naming)
- **Related:** `docs/decisions/0005-canonical-task-identity-and-child-references.md`,
  `docs/decisions/0007-plans-project-foreign-key.md`,
  `docs/decisions/0008-direct-sql-foreign-key-enforcement.md`,
  `docs/decisions/0003-project-context-env.md`,
  `docs/archive/orphaned-task-notes.md`, `src/roles/orchestrator.agents.md`,
  `src/storage/task_store.py`

## Context

Two questions about a plan are still answered ad hoc, and both answers are wrong
once more than one plan is in flight.

**1. "Is this plan finished?"** There is no completion primitive. `plans` has no
status column, and the orchestrator loop decides by counting pending tasks
(`src/orchestrator_agent.py`, `docs/SPEC.md` — stop when there are no pending
tasks left, or when the pending count stops changing). A pending count is not
completion: a plan whose remaining tasks are all `review` or `blocked` has no
pending tasks and is not finished, and nothing exposes per-status totals.

**2. "Where does this task's worktree and branch live?"**
`src/roles/orchestrator.agents.md` fixes the names as `worktrees/<task_id>`,
branch `task/<task_id>`, and the preserved failure branch
`circuit-breaker/<task_id>`. They contain only the task label. Labels are unique
only **per plan** (`docs/decisions/0005-canonical-task-identity-and-child-references.md`),
and `docs/archive/orphaned-task-notes.md` records the same labels —
`task-001`, `task-002`, `task-004` — existing in both `agentic` and
`vote_social`. So `vote_social`'s `task-001` and `agentic`'s `task-001` want the
same directory `worktrees/task-001` and the same branch `task/task-001`: git
refuses to create either the second time, and a run row that records the name
cannot say which plan it belonged to. Every worktree and branch in this
repository today is un-scoped: worktrees `worktrees/task-014` on branch
`task/task-014` and `worktrees/recursive-folder-memory-creation` on branch
`task/recursive-folder-memory-creation`, plus branch `task/project-foundation-part1`
and two preserved failure branches, `circuit-breaker/dev-env-setup-environment`
and `circuit-breaker/recursive-folder-memory-creation`. Each is one plan away
from a collision, and labels are slugs (`recursive-folder-memory-creation`), not
only `task-NNN`.

`docs/archive/orphaned-task-notes.md` is the reference case for both questions:
the mis-groomed plans in that file had the same task labels as a live plan, and
were only recoverable because someone wrote the content down.

## Decision

**Plan completion is derived, never stored: a single SQL view `plan_completion`
keyed on `plans.id` returns a fixed column set with the total, the per-status
counts, and an `is_complete` flag. Plan-scoped artifacts carry the plan id as a
path/ref segment: `worktrees/<plan_id>/<task_id>`,
`task/<plan_id>/<task_id>`, `circuit-breaker/<plan_id>/<task_id>`.**

## Part 1 — Derived plan completion

### No stored completion state

- `plans` gains **no** `status`, `completed_at`, `is_complete`, or `task_count`
  column, and `tasks` gains no completion flag. `plans.status_values_json`
  remains the list of admissible task statuses (default
  `["pending","in_progress","blocked","review","done"]`) and is never read as a
  completion signal.
- Completion is recomputed from `tasks` on every read. It cannot drift, needs no
  backfill, and no writer can set it wrong.

### The `plan_completion` view

One SQL view, one row per `plans` row (including plans with no tasks), created
by the same migration that establishes the canonical `tasks` shape
(`docs/decisions/0005-canonical-task-identity-and-child-references.md`):

| Column | SQLite type | Python type | Meaning |
|---|---|---|---|
| `plan_id` | `TEXT` | `str` | `plans.id` — the key of the row |
| `task_count` | `INTEGER` | `int` | total tasks in the plan |
| `pending_count` | `INTEGER` | `int` | tasks with `status = 'pending'` |
| `in_progress_count` | `INTEGER` | `int` | tasks with `status = 'in_progress'` |
| `blocked_count` | `INTEGER` | `int` | tasks with `status = 'blocked'` |
| `review_count` | `INTEGER` | `int` | tasks with `status = 'review'` |
| `done_count` | `INTEGER` | `int` | tasks with `status = 'done'` |
| `other_count` | `INTEGER` | `int` | tasks whose `status` is outside the canonical set |
| `is_complete` | `INTEGER` | `bool` | `1` = plan complete, `0` = not complete |

```sql
CREATE VIEW plan_completion AS
SELECT
    p.id AS plan_id,
    COUNT(t.task_pk) AS task_count,
    COALESCE(SUM(CASE WHEN t.status = 'pending' THEN 1 ELSE 0 END), 0) AS pending_count,
    COALESCE(SUM(CASE WHEN t.status = 'in_progress' THEN 1 ELSE 0 END), 0) AS in_progress_count,
    COALESCE(SUM(CASE WHEN t.status = 'blocked' THEN 1 ELSE 0 END), 0) AS blocked_count,
    COALESCE(SUM(CASE WHEN t.status = 'review' THEN 1 ELSE 0 END), 0) AS review_count,
    COALESCE(SUM(CASE WHEN t.status = 'done' THEN 1 ELSE 0 END), 0) AS done_count,
    COALESCE(SUM(CASE WHEN t.task_pk IS NOT NULL
                       AND (t.status IS NULL OR t.status NOT IN
                            ('pending','in_progress','blocked','review','done'))
                  THEN 1 ELSE 0 END), 0) AS other_count,
    CASE WHEN COUNT(t.task_pk) > 0
          AND COALESCE(SUM(CASE WHEN t.status = 'done' THEN 1 ELSE 0 END), 0) = COUNT(t.task_pk)
         THEN 1 ELSE 0 END AS is_complete
FROM plans p
LEFT JOIN tasks t ON t.plan_id = p.id
GROUP BY p.id;
```

- The row is keyed on `plans.id` and is produced by a `LEFT JOIN`, so a plan
  with zero tasks still has exactly one completion row. `COUNT(t.task_pk)`
  counts tasks, not plans (`task_pk` is the canonical task identity from ADR
  0005).
- SQLite has no boolean type; `is_complete` is `INTEGER` `0` or `1` and is
  surfaced in Python as `bool`.
- The per-status counts are **fixed columns**, not a JSON object, so the result
  shape never varies with the data.

### Complete status set

The complete status set is `('done',)`. A task is complete if and only if
`tasks.status = 'done'`, exported once as
`TASK_COMPLETE_STATUSES = ("done",)` in `src/storage/schema.py` next to
`TASK_STATUSES`. `review` is **not** complete — a task in `review` is waiting for
the orchestrator's decision, and the orchestrator sets `done` only after the
merge (`src/roles/orchestrator.agents.md`, step 10). `blocked` is not complete.

It is a constant of the schema, **not** of the plan: `plans.status_values_json`
is the list of statuses a plan admits and has no say in what "complete" means — a
plan that omits `done` from its own list still reports complete only for
`tasks.status = 'done'`, and a plan that adds a custom status gets `other_count`
for it and no completion credit. The view SQL is assembled in
`src/storage/schema.py` from those two constants, so `TASK_STATUSES` and
`TASK_COMPLETE_STATUSES` are the only place the status sets are written down.

### The rule

```
is_complete = 1  iff  task_count > 0  and  done_count = task_count  and  other_count = 0
```

### Zero-task plan

A plan with no tasks has `task_count = 0`, every per-status count `0`, and
`is_complete = 0`. **An empty plan is not complete.** The `task_count > 0`
guard is required precisely because `done_count = task_count` is trivially true
at zero; without it an empty plan would report itself finished, and the
orchestrator would stop on a plan that has never been groomed.

### Non-canonical status values

`tasks.status` is constrained by `CHECK (status IN ('pending','in_progress',
'blocked','review','done'))`, so a well-formed database cannot hold an
off-list value. `other_count` exists so the view stays correct if that ever
stops being true (a legacy row, a table rebuilt without the `CHECK`, a future
status added to `TASK_STATUSES` before the view is updated):

- a value outside `TASK_STATUSES` is counted in `other_count` and in **no**
  canonical per-status column, never in `done_count`;
- `other_count > 0` forces `is_complete = 0` — an unknown status is treated as
  **not complete**, never as complete.

### Python surface

- `PlanStore.plan_completion(plan_id: str) -> Optional[Dict[str, Any]]` in
  `src/storage/task_store.py` reads the view by `plan_id`, returns `None` when
  the plan id is unknown, and otherwise returns a dict with exactly the nine
  view column names, with `is_complete` coerced with `bool(...)`.
- `is_complete` is the single source of truth for "plan finished". The
  orchestrator's stop condition must read it; `pending_count == 0` is **not**
  equivalent (a plan whose tasks are all `review` or `blocked` has
  `pending_count = 0` and `is_complete = 0`).
- `plan_completion` is a view, not a table: `EXPECTED_TABLES` in
  `src/storage/schema.py` is unchanged, and schema tests assert the view exists.

## Part 2 — Plan-scoped artifact names

### Formats

| Artifact | Format string | Plan `agentic`, label `task-001` | Plan `vote_social`, label `task-001` |
|---|---|---|---|
| worktree path (relative to `projects.path`) | `worktrees/<plan_id>/<task_id>` | `worktrees/agentic/task-001` | `worktrees/vote_social/task-001` |
| task branch | `task/<plan_id>/<task_id>` | `task/agentic/task-001` | `task/vote_social/task-001` |
| circuit-breaker branch | `circuit-breaker/<plan_id>/<task_id>` | `circuit-breaker/agentic/task-001` | `circuit-breaker/vote_social/task-001` |

Resolved absolute worktree paths, using the registered `projects.path` values
(`agentic` → `/home/pdavis/dev/agentic`, `vote_social` →
`/home/pdavis/dev/agentic/projects/vote_social`):

- `agentic/task-001` → `/home/pdavis/dev/agentic/worktrees/agentic/task-001`
- `vote_social/task-001` → `/home/pdavis/dev/agentic/projects/vote_social/worktrees/vote_social/task-001`

Both plans reuse the label `task-001` and every one of the three names differs,
so two plans can never fight over a worktree directory, a branch ref, or a
preserved failure branch.

### Rules

- `<plan_id>` and `<task_id>` are inserted **verbatim**; nothing is hashed,
  truncated, or rewritten. Both segments must match `^[a-z0-9][a-z0-9_-]*$`.
  A value that does not (empty, containing `/`, `.`, whitespace, or uppercase)
  raises `ValueError` **before** any git command runs — there is no silent
  substitution. Plan ids produced by `derive_plan_id`
  (`src/storage/task_store.py`) and every task label in use today — `task-014`,
  `task-003a`, `develop-pgvector-schema`, `verify-oauth-identity`, plus the
  branch-only slug `recursive-folder-memory-creation` — already conform.
- The `<plan_id>` segment comes from the resolved plan context
  (`AGENTIC_PLAN_ID`, `docs/decisions/0003-project-context-env.md`; the
  `projects.plan_id` of the active project) — never derived from the current
  directory, and never optional.
- The worktree path is relative to the project repository root (`projects.path`)
  and stays inside it, as today. The strings recorded in `runs.workspace` and
  `runs.branch` are exactly these values
  (`docs/decisions/0001-run-registry-contracts.md`, as amended 2026-12-20).
- All three names are produced by module-level helpers in
  `src/orchestrator_agent.py` — `task_worktree_path(plan_id, task_id)`,
  `task_branch_name(plan_id, task_id)`,
  `circuit_breaker_branch_name(plan_id, task_id)` — and no other module builds
  these strings. The merge agent receives them as `branch` and `workspace`
  values; it does not construct them.
- Readers that need to map a worktree or branch back to a task split on the
  fixed prefix and the two segments, in that order: the plan segment is always
  the one before the label.

### Rename consequence

`src/roles/orchestrator.agents.md` currently records `worktrees/<task_id>`
(step 4), `task/<task_id>` (steps 4 and 9), and `circuit-breaker/<task_id>`
(step 11). Those three strings must be updated to the formats above by the
orchestrator change; until then the role document is stale and the ADR wins.

Existing worktrees and branches are **not** renamed. `worktrees/task-014` on
`task/task-014` in this repository keeps its name until it is merged and
removed; the new format applies to worktrees and branches created after the
orchestrator change. Renaming a live worktree would move a directory out from
under a running container and rewrite refs mid-flight.

## Alternatives considered

- **Store `plans.status` / `plans.completed_at`.** Rejected: a denormalized copy
  of `tasks.status` that every status write must remember to update, that can
  drift, and that needs a backfill for existing plans. The derived view is one
  aggregate over the existing `idx_tasks_plan_status` index.
- **Treat a zero-task plan as complete** (or use `done_count = task_count`
  without the `task_count > 0` guard). Rejected: an ungroomed or emptied plan
  would report finished and stop the orchestrator loop.
- **Count `review` as complete.** Rejected: `review` means the work is waiting
  for the orchestrator's decision; merging is what completes a task.
- **Per-status counts as one JSON object (`json_group_object`).** Rejected: the
  result shape would vary with the data and every reader would have to parse and
  guess; the fixed nine-column shape is a stable contract.
- **Compute completion only in Python from `list_tasks`.** Rejected: every caller
  would re-implement the rule (and get the zero-task and non-canonical cases
  wrong differently); one view means one definition.
- **Scope the worktree path but not the branch** (or vice versa). Rejected:
  `git worktree add` fails when the directory exists and `git checkout -b` fails
  when the ref exists, so a partial fix still collides on the other half.
- **`worktrees/<plan_id>-<task_id>` / `task/<plan_id>-<task_id>`.** Rejected:
  both segments may contain `-` (`task-001` does), so the split point would be
  ambiguous; two path segments are unambiguous and readable.
- **Opaque names with a hash suffix (`worktrees/task-001-3f9a1c2b`).**
  Rejected: not derivable from plan + label, and unreadable in the run board and
  in `runs.workspace`.
- **Slugify or truncate the segments silently.** Rejected: two different plan
  ids could map to one namespace, and a silently changed name cannot be found
  again; a `ValueError` is loud and happens before any git state changes.

## Consequences

- `src/storage/schema.py` gains the `plan_completion` view in the migration that
  rebuilds `tasks` (ADR 0005), and `TASK_COMPLETE_STATUSES = ("done",)`;
  `TASK_STATUSES` is unchanged.
- `PlanStore.plan_completion(plan_id)` is the only supported way to ask whether
  a plan is finished; `pending_tasks`/`get_pending_tasks` keep their meaning
  ("what can I run next"), which is a different question.
- The orchestrator loop's stop condition changes from a pending count to
  `is_complete`; a plan with only `review` or `blocked` tasks now stops as an
  incomplete plan rather than as a finished one, which is a visible behaviour
  change for such plans.
- `src/roles/orchestrator.agents.md` needs the three name formats updated (a
  role-document change, not part of this task). The git tool signatures
  (`git_create_worktree`, `git_create_branch`, `git_delete_branch`) are
  unchanged — they take a path and a branch name and do not care what is in
  them.
- Longer worktree paths nest one directory deeper
  (`worktrees/<plan_id>/<task_id>`); the existing per-project worktree directory
  is still inside the project repository root.
- Out of scope: the `tasks` rebuild and child foreign keys (ADR 0005), the
  `plans.project` foreign key (ADR 0007), the enforced connection helper
  (ADR 0008), and any role-document or orchestrator code change.
