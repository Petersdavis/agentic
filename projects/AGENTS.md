# AGENTS.md — Plan & Task Collaboration Rules

This directory contains independent git repository projects. 
Each project should have a directory at ./projects/<project_name>/plan/ 

## Files

| Path | Purpose | Who writes |
|------|---------|------------|
| [`progress.json`](progress.json:1) | Master roadmap & task specification ledger. | Planner agents create/groom; Workers/Orchestrator update `status` & `notes`. |
| [`AGENTS.md`](AGENTS.md:1) | This file. | Planner agents only. |

## Task Schema

Every task object in `progress.json` contains:

```json
{
  "id": "unique-kebab-case-id",
  "title": "Short human readable title",
  "phase": "step-1-auth",
  "status": "pending",
  "requirements": [
    "Clear, testable requirement statements."
  ],
  "context": [
    "frontend/**",
    "frontend/src/components/User.tsx"
  ],
  "depends_on": ["other-task-id"],
  "notes": "Optional free-form notes / diagnostics (worker/orchestrator-owned)."
}
```

### Field rules

- **`id`** — unique, stable, kebab-case. Never reuse or rename an id once created.
- **`title`** — short description of the deliverable.
- **`phase`** — one of the roadmap steps, e.g. `step-1-auth`, `step-2-profile`,
  `step-3-matching`, `step-4-messaging`, `infra`.
- **`status`** — one of:
  - `pending` — not started
  - `in_progress` — actively being worked
  - `blocked` — waiting on a dependency or external input
  - `review` — implementation done, awaiting review
  - `done` — complete and verified
- **`requirements`** — explicit, verifiable statements of what "done" means.
- **`context`** — glob file paths indicating the approximate area of work.
  Use broad globs for bootstrapping (e.g. `frontend/**`) and specific paths for
  focused work (e.g. `frontend/src/components/User.tsx`).
- **`depends_on`** — array of task ids that must reach `done` first. May be empty.
- **`notes`** — optional scratch space for workers and reviewer diagnostics.

## Collaboration Rules

1. **Single source of truth is `progress.json`.** All task specifications,
   acceptance criteria, execution statuses, and notes live centrally in `progress.json`.
2. **Planner ownership & Task Dispatch.** Planner agents own the structure of
   `progress.json` and extract individual task specifications to pass directly
   into worker agents.
3. **No Redundant Task Files.** Individual `tasks/<id>.json` files are deprecated
   and eliminated to prevent data duplication and desynchronization.
4. **Worker agents update `status` and `notes`.** Workers and orchestrators update
   `status` and `notes` fields in `progress.json` using atomic `jq`.
5. **Never delete a task.** If obsolete, set `status` to `done` and explain in
   `notes`.

## Tooling: `jq`

`jq` is available in the environment and is the preferred tool for reading and
updating JSON safely. Examples:

```bash
# List all task ids and statuses
jq -r '.tasks[] | "\(.id)\t\(.status)"' projects/parade/plan/progress.json

# Extract a single task specification for the worker
jq '.tasks[] | select(.id == "frontend-bootstrap")' projects/parade/plan/progress.json

# Update status field for a task
jq --arg id "frontend-bootstrap" --arg status "in_progress" \
  '(.tasks[] | select(.id == $id) | .status) = $status' \
  projects/parade/plan/progress.json > /tmp/progress.json \
  && mv /tmp/progress.json projects/parade/plan/progress.json

# Update worker/reviewer notes in progress.json
jq --arg id "frontend-bootstrap" --arg notes "Completed unit tests and lint checks." \
  '(.tasks[] | select(.id == $id) | .notes) = $notes' \
  projects/parade/plan/progress.json > /tmp/progress.json \
  && mv /tmp/progress.json projects/parade/plan/progress.json
```

Always write to a temp file and `mv` it back to avoid truncating the source on
failure. Validate with `jq empty <file>` before committing changes.
