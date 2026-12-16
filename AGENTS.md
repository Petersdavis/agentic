# AGENTS.md — Agent Operations & Orchestration Guide

Welcome to the **Agentic** multi-project orchestrator repository. If you are an AI agent operating in this repository, read and follow these rules strictly.

---

## 🧭 Repository Map

| Path | Purpose | Ownership / Access |
|---|---|---|
| [`.shared_orchestrator/`](file:///home/pdavis/dev/agentic/.shared_orchestrator) | LangGraph-based workflow orchestrator | Orchestrator / Planner agents |
| [`.shared_orchestrator/graph.py`](file:///home/pdavis/dev/agentic/.shared_orchestrator/graph.py) | Master StateGraph definition | Orchestrator agents |
| [`.shared_orchestrator/plan_store.py`](file:///home/pdavis/dev/agentic/.shared_orchestrator/plan_store.py) | Unified SQLite plan & task repository (`plans`, `tasks`, `task_dependencies`, `task_notes`) | Planner & Orchestrator |
| [`.shared_orchestrator/roles/`](file:///home/pdavis/dev/agentic/.shared_orchestrator/roles) | Role prompts & constraints for worker/reviewer/planner agents | System definitions |
| [`plan/orchestrator.db`](file:///home/pdavis/dev/agentic/plan/orchestrator.db) | Primary SQLite database storing project registry, plans, tasks, dependencies, notes & memories | Sole source of truth |
| [`plan/logs/`](file:///home/pdavis/dev/agentic/plan/logs) | Multi-stream execution telemetry logs | Orchestrator / Worker / Containers |
| [`projects/`](file:///home/pdavis/dev/agentic/projects) | Individual application repositories | Sub-project workspaces |
| [`docker/`](file:///home/pdavis/dev/agentic/docker) | Dockerfiles and container configurations for task isolation | Shared infrastructure |

---

## 🔒 Golden Rules of Engagement

### 1. Serial Execution & Explicit Task Targeting
Work on any project plan proceeds **serially** (or across user-selected target tasks in interactive mode). Unless specific tasks are explicitly picked by the user, always check:
- Are all dependencies in `depends_on` marked `done`?

### 2. State & Database Modification Boundaries
- **Single Source of Truth**: `plan/orchestrator.db` (`plans`, `tasks`, `task_dependencies`, `task_notes`, `projects`) is authoritative for the entire roadmap, task specifications, requirements, context globs, and execution status.
- **Planner Ownership & Task Delivery**: The Planner / Orchestrator manages SQLite plans via `PlanStore`, queries the current task specification, and passes the localized task specification directly to the worker in its execution state and prompt.
- **Atomic SQLite Updates**: Task `status`, `notes`, and note history are updated atomically inside SQLite transactions via `PlanStore`.

### 3. Docker Containers & Ephemeral Git Workspaces
- All task development occurs inside isolated **Docker containers**.
- Each task operates in an ephemeral Git workspace (e.g., git worktree on an isolated feature branch).
- Never leave untracked temporary files or dirty states in the main branch.
- Once a task passes review and is committed, clean up the ephemeral workspace.

### 4. Role Responsibilities
- **Interactive Planning Agent**: Converses with the user to inspect/query SQLite plans, groom raw work requests into atomic task proposals, retrieve relevant memories for those proposals, add/edit/reorder tasks, update task states, execute SQL or Python against `PlanStore`, and pick specific tasks to work on before committing them.
- **Planner / Orchestrator**: Queries `PlanStore`, selects the next pending unblocked (or user-selected) task, provisions the workspace, and triggers the worker.
- **Code Writer**: Receives the task specification directly from the orchestrator, modifies code within the `context` globs, executes validation tests, and requests review.
- **Reviewer / QA**: Inspects `git diff`, ensures acceptance criteria are satisfied, verifies tests pass, and marks `done` (or rejects with actionable feedback). Circuit breaker halts execution after 3 failed attempts.

---

## 🛠️ Tooling & Command Patterns (SQLite & Pytest)

Inspecting and querying the SQLite plan store:

```bash
# 1. List projects and pending counts via sqlite3
sqlite3 -header -column plan/orchestrator.db \
  "SELECT id, name, plan_id FROM projects ORDER BY name;"

# 2. List tasks for a project plan
sqlite3 -header -column plan/orchestrator.db \
  "SELECT position, id, status, phase, title FROM tasks WHERE plan_id = 'options' ORDER BY position;"

# 3. Launch interactive planning mode for a project
pdm run python .shared_orchestrator/main.py options --plan
```

### Running Orchestrator Tests

`pyproject.toml` configures `pytest` to collect `./tests` and exclude `projects/`:

```bash
pdm run pytest
```

---

## ⚙️ Antigravity CLI Permissions Note

Antigravity CLI enforces a permission boundary. Agents cannot modify their own permissions file (`~/.gemini/antigravity-cli/settings.json`).
Users can authorize CLI commands (such as `sqlite3`, `git`, `docker`, `pdm`, read/write utilities) by configuring `~/.gemini/antigravity-cli/settings.json` or by running the `/permissions` slash command in the CLI.
