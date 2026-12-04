# AGENTS.md — SQLite Plan & Task Collaboration Rules

This directory contains the shared SQLite orchestrator database (`orchestrator.db`) and runtime telemetry logs (`logs/`).

## Layout

| Path | Purpose | Who writes |
|------|---------|------------|
| `orchestrator.db` | Primary SQLite store (`projects`, `plans`, `tasks`, `task_dependencies`, `task_notes`, `memories`). | Interactive Planning Agent, Planner, Orchestrator, Memory Curator. |
| `logs/` | Multi-stream execution logs (`orchestrator.log`, `worker.log`, `container.log`). | Telemetry subsystem. |
| `AGENTS.md` | Collaboration guide for plan & task state. | Maintainers / Planner agents. |

## Task Schema (`tasks` + `task_dependencies` + `task_notes`)

Hydrated task dictionaries managed by `PlanStore` contain:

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
  "notes": "Optional scratchpad & reviewer diagnostics."
}
```

### Status Values

- `pending` — ready or waiting on prerequisites
- `in_progress` — actively executing in an ephemeral workspace
- `blocked` — halted by circuit breaker or external blocker
- `review` — worker execution complete, awaiting reviewer decision
- `done` — verified and merged

## Collaboration Rules

1. **Single source of truth is SQLite (`orchestrator.db`).** All plans, task specifications, dependency edges, statuses, and note histories live in SQLite via `PlanStore`.
2. **Workers receive task specs in prompt/state.** Code Writer agents operate inside isolated worktrees and do not directly mutate the host `orchestrator.db`.
3. **Interactive SQLite Planning Agent.** Users and planning agents can freely query, add, edit, reorder, update task statuses, and pick specific tasks to execute against `orchestrator.db`.
