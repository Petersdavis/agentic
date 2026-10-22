# AGENTS.md — Agent Operations & Orchestration Guide

Welcome to the **Agentic** multi-project orchestrator repository. If you are an AI agent operating in this repository, read and follow these rules strictly.

---

## 🧭 Repository Map

| Path | Purpose | Ownership / Access |
|---|---|---|
| [`.shared_orchestrator/`](file:///home/pdavis/dev/agentic/.shared_orchestrator) | LangGraph-based workflow orchestrator | Orchestrator / Planner agents |
| [`.shared_orchestrator/graph.py`](file:///home/pdavis/dev/agentic/.shared_orchestrator/graph.py) | Master StateGraph definition | Orchestrator agents |
| [`.shared_orchestrator/roles/`](file:///home/pdavis/dev/agentic/.shared_orchestrator/roles) | Role prompts & constraints for worker/reviewer/planner agents | System definitions |
| [`projects/`](file:///home/pdavis/dev/agentic/projects) | Individual application repositories | Sub-project workspaces |
| [`projects/<name>/plan/progress.json`](file:///home/pdavis/dev/agentic/projects) | Master roadmap, task specifications, status & notes | Planner manages; Sole source of truth |
| [`docker/`](file:///home/pdavis/dev/agentic/docker) | Dockerfiles and container configurations for task isolation | Shared infrastructure |

---

## 🔒 Golden Rules of Engagement

### 1. 100% Serial Execution
Work on any project plan must proceed **top-to-bottom, strictly serially**. Do not attempt to run multiple tasks in parallel unless explicitly instructed. Always check:
- Is the preceding task `done`?
- Are all dependencies in `depends_on` marked `done`?

### 2. State & File Modification Boundaries
- **Single Source of Truth**: `projects/<name>/plan/progress.json` is authoritative for the entire roadmap, individual task specifications, requirements, context globs, and execution status.
- **Planner Ownership & Task Delivery**: The Planner / Orchestrator manages `progress.json`, extracts the current task details using `jq` (`jq '.tasks[] | select(.id == "<task_id>")' progress.json`), and passes the localized task specification directly to the worker in its execution state and prompt.
- **Elimination of Redundant Task Files**: Individual `tasks/<id>.json` files are deprecated and redundant. Retaining a single ledger in `progress.json` avoids drift and desynchronization.
- **Worker & Orchestrator Mutability**: Task `status` and `notes` are updated directly in `progress.json` via atomic `jq`.
- **Atomic file updates**: Always use a temporary file with `mv` when using `jq` to prevent file corruption.

### 3. Docker Containers & Ephemeral Git Workspaces
- All task development should occur inside isolated **Docker containers**.
- Each task operates in an ephemeral Git workspace (e.g., git worktree or isolated feature branch).
- Never leave untracked temporary files or dirty states in the main branch.
- Once a task passes review and is committed, clean up the ephemeral workspace.

### 4. Role Responsibilities
- **Planner / Orchestrator**: Traverses `progress.json`, selects the next pending unblocked task, extracts task details, provisions workspace, and triggers the worker.
- **Code Writer**: Receives the task specification directly from the orchestrator, updates `status` to `in_progress`, modifies code within the `context` globs, executes validation tests, and requests review.
- **Reviewer / QA**: Inspects `git diff`, ensures acceptance criteria are satisfied, verifies tests pass, and marks `done` (or rejects with actionable feedback). Circuit breaker halts execution after 3 failed attempts.

---

## 🛠️ Tooling & Command Patterns (`jq`)

When reading and modifying plan files, use `jq` with safe temp files:

```bash
# 1. Find the next pending unblocked task in a project
jq -r '.tasks[] | select(.status == "pending") | .id' projects/<project>/plan/progress.json | head -n 1

# 2. Extract current task details to pass to the worker
jq '.tasks[] | select(.id == "<task_id>")' projects/<project>/plan/progress.json

# 3. Update status to 'in_progress' (atomic jq)
jq --arg id "<task_id>" --arg status "in_progress" \
  '(.tasks[] | select(.id == $id) | .status) = $status' \
  projects/<project>/plan/progress.json > /tmp/progress.json \
  && mv /tmp/progress.json projects/<project>/plan/progress.json

# 4. Update worker/reviewer notes directly in progress.json (atomic jq)
jq --arg id "<task_id>" --arg notes "Completed implementation and validated tests." \
  '(.tasks[] | select(.id == $id) | .notes) = $notes' \
  projects/<project>/plan/progress.json > /tmp/progress.json \
  && mv /tmp/progress.json projects/<project>/plan/progress.json

# 5. Mark task 'done' upon review approval
jq --arg id "<task_id>" --arg status "done" \
  '(.tasks[] | select(.id == $id) | .status) = $status' \
  projects/<project>/plan/progress.json > /tmp/progress.json \
  && mv /tmp/progress.json projects/<project>/plan/progress.json
```

### Running Orchestrator Tests

When running tests from the root repository, always target `./tests` explicitly so `pytest` does not traverse and collect tests from sub-repositories under `projects/`:

```bash
pdm run pytest ./tests
```

---

## ⚙️ Antigravity CLI Permissions Note

Antigravity CLI enforces a permission boundary. Agents cannot modify their own permissions file (`~/.gemini/antigravity-cli/settings.json`).
Users can authorize CLI commands (such as `jq`, `git`, `docker`, `pdm`, read/write utilities) by configuring `~/.gemini/antigravity-cli/settings.json` or by running the `/permissions` slash command in the CLI.
