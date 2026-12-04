# AGENTS.md — Sub-Project Plan & Workspace Guide

Sub-projects live under `projects/<name>/` and are registered in the workspace SQLite database (`plan/orchestrator.db`).

## Layout per Project

| Path | Purpose |
|------|---------|
| `projects/<name>/` | Sub-project git repository and source tree. |
| `projects/<name>/plan/logs/` | Per-project execution logs (`orchestrator.log`, `worker.log`, `container.log`). |
| `projects/<name>/plan/issues.<task_id>.md` | Diagnostic reports written if the 3-attempt circuit breaker trips. |

## Task & Plan Management

1. **SQLite Source of Truth:** Project roadmaps, tasks, dependencies, statuses, and note histories are stored centrally in `plan/orchestrator.db` (keyed by `plan_id`) and accessed via `PlanStore` and `ProjectRegistry`.
2. **Interactive Planning:** Run `pdm run python .shared_orchestrator/main.py <project> --plan` to inspect tasks, update task states, execute SQLite queries, add/modify tasks, or pick specific tasks to run.
3. **Ephemeral Workspaces:** Each task runs inside an isolated git worktree and technology-specific Docker container (`agentic-pdm:latest`, `agentic-firebase:latest`, `agentic-android:latest`, or `flex-worker:latest`).
