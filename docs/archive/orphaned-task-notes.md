# Orphaned task notes recovered from `vote_social` (2026-12-20)

These six `task_notes` rows were authored by `task_groomer` but are attached to
`vote_social` legacy task ids (`task-001`, `task-002`, `task-004`). The content
belongs to two *different* plans that were groomed and then never persisted as
plan rows, so the notes landed on `vote_social` rows that happen to share the
same task ids.

Both orphan plans are recoverable from this file only. The rows were deleted
from `db/agentic.db` on 2026-12-20; content is preserved verbatim below.

## Root cause

`tasks` is keyed `PRIMARY KEY (plan_id, id)`, so a task id is unique only
*within* a plan. `task_notes` carries the same `(plan_id, task_id)` pair as a
foreign key, so a note written for a plan that was never persisted (or was
re-groomed under a different plan id) attaches to whichever plan happens to own
that task id. `task-001`, `task-002`, and `task-004` exist in both `agentic` and
`vote_social`.

## Group A — identity-oauth verification plan (8 tasks, task-001 … task-008)

Groomed 2026-12-18T23:37Z against `vote_social`. Only `verify-oauth-identity`
survived as a task row; the other seven tasks were never persisted.

### note 9 — vote_social/task-001 — 2026-12-18T23:37:08.364Z

This is a documentation/decision task, so it introduces no code API and needs no
automated test files; `api` and `tests` are intentionally empty and acceptance
is verified by document review, with task-008 citing this doc as the authority.
No file memories were supplied, so the repository-pinned Rust version and
workspace command set are taken from the repository itself at authoring time and
copied verbatim into the doc rather than invented here; if the repository pins no
toolchain explicitly, record the version used by the repository's CI workflow and
state that assumption in the doc. Do not expand into the evidence-collection
scope owned by tasks 002-008, and do not rebase or re-cut the branch here.

### note 12 — vote_social/task-002 — 2026-12-18T23:37:12.340Z

This is a read-only evidence task: no source code, build configuration, or test
files are created or modified, so `files_to_modify` and `tests` are intentionally
empty and the verification checks above are the task's tests.
`docs/decisions/0001-google-oauth-verification-plan.md` is owned by task-001 and
must be read but never edited. Resolved ambiguities: (1) the target branch and
commit are whatever task-001's plan records, defaulting to `task/identity-oauth`
and `fffae66` only if the plan records that target or records no override;
(2) all checks are run against the local repository with `git` only, and failures
are recorded as blocking findings rather than repaired; (3) this task confirms
only main's `backend/src` baseline and the branch-to-main relationship — it does
not enumerate the branch diff (task-003), inspect `.rustwork/` (task-004), run
builds or tests (task-005), or review API/security behavior (task-006, task-007).

### note 8 — vote_social/task-004 — 2026-12-18T23:37:07.960Z

No file memories were supplied for this chunk, so the document path and section
structure are fixed here by this specification. This is a read-only evidence
task: use only read-only git inspection commands (e.g.
`git ls-tree -r --name-only <commit> -- .rustwork/`, `git cat-file -t`,
`git rev-list --count`) and never rebase, checkout, reset, or otherwise mutate
the repository. The `tests` and `files_to_modify` arrays are intentionally empty
because the deliverable is a single evidence document with no code or automated
test files; verification of this task is the reproducibility of the commands
recorded in the document. If no rebased or re-cut candidate branch exists when
the audit runs, do not block on it — record the explicit 'no replacement
candidate available at audit time' statement and still complete the
verified-branch `.rustwork/` presence/absence check and the blocking statement.
The 11,519 file and 3.8M line figures are approximations and must be labeled as
approximate. Do not re-derive task-003's full diff inventory or compile the final
merge recommendation (task-008 owns that); this document covers only the
`.rustwork/` blocker and the removal acceptance-criteria validation.

## Group B — run-observability plan, first grooming pass

Groomed 2026-12-19T21:50Z against `vote_social`. Re-groomed 17 minutes later as
the 13-task `agentic` plan that is currently in flight, so these three notes are
superseded by the `agentic` requirements.

### note 22 — vote_social/task-001 — 2026-12-19T21:50:56.743Z

No file or semantic memories were supplied. Chosen naming uses the
`VOTE_SOCIAL_` prefix for run environment variables to avoid overloading
`TRACEPARENT` or colliding with LGTM telemetry. This is a decision-only task: no
executable code, schema migration, RunStore, launcher instrumentation, CLI, UI,
or test files are created. Downstream tasks 002-008 must consume these exact
names, event kinds, constants, and policies; task-002 remains responsible for UI
delivery and launch behavior.

### note 20 — vote_social/task-002 — 2026-12-19T21:50:43.049Z

Documentation-only decision task: no Python source, dependency, or test files are
created or modified, so tests is empty by design and verification is by the
acceptance_criteria checklist against the ADR text. The prompt supplied no file
memories, so memory_refs is empty; the worker must derive the CLI
binary/subcommand naming, project-identity source, and module path convention
from the repository rather than inventing a parallel convention. Decisions
recorded here are the single source of truth for task-007 (read-only UI
implementation) and task-008 (CLI launch wiring): both downstream tasks must be
able to read the ADR and proceed without further choices, which is why every
decision field must resolve to one value with rationale and no TBDs. Constraints
fixed by other tasks and not re-opened here: the UI reads only through the
read-only RunStore access from task-004, makes no LLM calls, performs no registry
or SQLite writes, and must not restate or alter the storage policy,
retention/redaction policy, schema, instrumentation, telemetry, or orchestrator
logic owned by tasks 001, 003, 004, 005, 006, and the out-of-scope list.

### note 21 — vote_social/task-004 — 2026-12-19T21:50:45.992Z

Follow PlanStore's SqliteStore access pattern; rely on the task-003 migration and
do not edit migrations. Assign attempt via the create argument supplied by the
task-005 instrumentation helper rather than computing it inside RunStore. Compute
per-run event seq atomically inside a single IMMEDIATE transaction to avoid gaps
or races. list_active must not filter by age; staleness detection is owned by the
UI in task-007. Read-only mode must never issue INSERT/UPDATE/DELETE; if
SqliteStore does not expose a dedicated read-only connection, guard every write
method with a RuntimeError. Apply the task-001 storage-policy rules (redaction
and size limits) through one module-level helper in run_store.py so task-005 and
task-006 reuse the same logic; if the decision artifact records concrete limits,
encode exactly those values here. Store timestamps as UTC ISO-8601 strings.

## Note on the `VOTE_SOCIAL_` naming

Note 22 records a decision to prefix run environment variables with
`VOTE_SOCIAL_`. That contradicts ADR 0001, which fixes `ENV_RUN_ID =
"AGENTIC_RUN_ID"` and `ENV_PARENT_RUN_ID = "AGENTIC_PARENT_RUN_ID"` in
`src/runtime/run_context.py` (task-005). ADR 0001 is authoritative; treat the
`VOTE_SOCIAL_` naming as an artifact of the mis-targeted grooming pass.
