# Agentic

An agentic orchestration wrapper for **multi-agent, multi-project workflows**.

This repository manages automated software engineering across multiple sub-projects (`./projects/*`). An orchestrator drives execution 100% serially through a bespoke JSON-based plan and task graph, delegating individual tasks to specialized AI agents executing within isolated Docker containers and ephemeral Git workspaces.

---

## 🏗️ System Architecture

The Python LangGraph application has two distinct flows:

1. **Planning** — the user talks to an interactive planning agent that updates tasks, records notes, and can seed new memories.
2. **Execution** — the orchestrated LangGraph workflow that turns approved work into isolated Docker-based task execution.

The execution chart below reflects the logical flow defined in [`.shared_orchestrator/graph.py`](.shared_orchestrator/graph.py:157). In this pipeline, the planner does **not** inject memories directly into the worker process; it retrieves relevant memories, formats them into `memory_context`, and attaches that context to the task spec. The worker then receives that task spec and uses the injected memory context when building the worker prompt.

### Planning pipeline

```mermaid
flowchart TD
    U[User] --> M[main.py selection loop]
    M -->|open planning mode| IP[Interactive planning agent]
    IP -->|reads / updates| PS[PlanStore / SQLite tasks]
    IP -->|creates or updates| MS[Memory store]
    IP -->|returns response text| U
    U -->|switch to execution mode| E[Execution pipeline]
```

### Execution pipeline

```mermaid
flowchart TD
    Start[create_orchestrator_graph] --> G[groomer]

    subgraph Orchestrator[LangGraph workflow]
        G --> HR[human_review]
        HR -->|groomer approved = false| G
        HR -->|groomer approved = true| P[planner]

        P -->|current task found| CW[code_writer]
        P -->|no task / completed / stalled| End[END]

        CW --> M[memory_agent]
        M --> R[reviewer]

        R -->|APPROVED| P
        R -->|REJECTED| CW
        R -->|COMPLETED or STALLED| End
    end

    subgraph SharedState[Shared state and persistence]
        S[AgentState]
        PS[PlanStore / orchestrator.db]
        WS[WorkspaceManager]
        T[Telemetry]
    end

    G -.-> S
    HR -.-> S
    P -.-> S
    CW -.-> S
    M -.-> S
    R -.-> S

    P <--> PS
    P -->|retrieves relevant memories and writes memory_context| MC[task_spec.memory_context]
    MC --> CW
    CW <--> WS
    R <--> WS
    G <--> T
    P <--> T
    CW <--> T
    R <--> T

    subgraph ExecutionEnvironment[Isolated runtime]
        DC[Docker container]
        GW[Ephemeral Git worktree]
        DC --> GW
        GW -->|validation / commit| GC[cleanup]
    end

    CW -.->|executes inside| DC
    R -.->|executes inside| DC
 ```

### Key Components

1. **Top-Level Orchestrator (`.shared_orchestrator/`)**:
   - Built on [LangGraph](https://github.com/langchain-ai/langgraph) (see [`.shared_orchestrator/graph.py`](file:///home/pdavis/dev/agentic/.shared_orchestrator/graph.py)).
   - Coordinates the lifecycle: task selection, workspace provisioning, worker assignment, testing/review, and status reconciliation.
   - Role prompts and operational specifications live in [`.shared_orchestrator/roles/`](file:///home/pdavis/dev/agentic/.shared_orchestrator/roles/).

### Declarative Pipeline (YAML DAG)

The execution workflow is defined declaratively in
[`pipelines/orchestrator.yaml`](pipelines/orchestrator.yaml) and compiled into a
LangGraph `StateGraph` by the `dag_schema` package
([`.shared_orchestrator/dag_schema/`](.shared_orchestrator/dag_schema/)). To add
or edit a pipeline you edit YAML — not graph-wiring Python.

| Document | Read it for |
|----------|-------------|
| [`docs/dag_schema_quickstart.md`](docs/dag_schema_quickstart.md) | **Start here.** Task-oriented guide: add a node, add a verb/custom node, write conditions, inject context, UI vs runtime metadata. |
| [`docs/dag_schema.md`](docs/dag_schema.md) | Full schema field reference, execution contract, compiler, validation errors. |
| [`docs/frontend_contract.md`](docs/frontend_contract.md) | Frontend-editable JSON contract and backend save rules. |
| [`docs/migration/llm_conversion_prompt.md`](docs/migration/llm_conversion_prompt.md) | One-time LLM-assisted conversion process. |

```bash
# Validate a pipeline edit (no side effects, no LLM needed):
PYTHONPATH=.shared_orchestrator python -m dag_schema.migration.cli check \
    pipelines/orchestrator.yaml
```

2. **Project Repositories (`projects/*`)**:
   - Each subfolder under `projects/` represents an independent project (e.g., [`projects/parade`](file:///home/pdavis/dev/agentic/projects/parade), [`projects/android_sensor`](file:///home/pdavis/dev/agentic/projects/android_sensor), [`projects/options`](file:///home/pdavis/dev/agentic/projects/options)).
   - Projects maintain their own tech stack, tests, dependencies, and configuration.

3. **Plan Data Structure (`projects/<project>/plan/`)**:
   - **`progress.json`**: Master roadmap, task specifications, and status ledger for the project. Single source of truth.
   - **`AGENTS.md`**: Project-specific rules and instructions for participating agents.

4. **Containerized Execution & Ephemeral Git Workspaces**:
   - **Docker Isolation**: All code modifications and builds run in isolated containers defined under [`docker/`](file:///home/pdavis/dev/agentic/docker).
   - **Ephemeral Git Workspaces**: Each task runs in a dedicated, temporary Git branch or worktree.
   - **Lifecycle**:
     1. Orchestrator reads next `pending` task from `progress.json`.
     2. Spins up an ephemeral Git workspace and mounting container.
     3. Worker agent implements code and executes local validation tests.
     4. Reviewer verifies criteria and diff.
     5. On approval: atomic commit created, workspace cleaned up, and status updated to `done`.

### Master agent tools

The master agent is a tool-calling LangGraph loop. Tools are the only way it
inspects the repository, tracks progress, or delegates to sub-systems, and they
are attached to the chat model with `model.bind_tools(...)`:

- [`build_master_tools()`](src/tools/master_tools.py:36) in
  [`src/tools/master_tools.py`](src/tools/master_tools.py:1) assembles the tool
  registry from every tool module under [`src/tools/`](src/tools/).
- [`default_tools()`](src/master_agent.py:78) returns that registry to
  [`MasterAgent`](src/master_agent.py:136), which binds it before compiling the
  conversation graph. Without bound tools the model cannot emit structured tool
  calls and may print tool markup as plain text.
- Each tool is a LangChain `BaseTool` with a JSON schema, and unknown tool names
  return an explicit "not available" tool message rather than crashing the turn.
- Callers can inject a custom tool set with `MasterAgent(tools=[...])`.

Tool categories:

| Category | Tools | Purpose |
|----------|-------|---------|
| File | `read_file`, `list_files`, `search_text`, `write_file` | Inspect and summarize repository context; writes under `projects/**` are rejected |
| CLI entrypoints | `run_pipeline`, `run_agent` | Run MCP layer 1 pipelines (`task_groomer`, `repo_ingestion`, `worker_agent`, `review_agent`) and layer 2 roles via `src/exec_agent.py` |
| Shell / Docker / Git | `execute_command`, `docker_exec`, `git_status`, `git_diff`, `git_commit`, `git_create_branch`, `git_create_worktree`, `git_remove_worktree` | Privileged environment operations, governed by the role prompt |
| Progress | `todo_write` | Track multi-step master-agent work |

---

## 📋 Plan & Task Schema

Each project's `plan/progress.json` defines tasks with the following JSON schema:

```json
{
  "id": "unique-kebab-case-id",
  "title": "Concise task title",
  "phase": "step-1-foundation",
  "status": "pending",
  "requirements": [
    "Explicit, verifiable acceptance criteria."
  ],
  "context": [
    "src/components/Target.tsx"
  ],
  "depends_on": ["previous-task-id"],
  "notes": "Worker scratch space and reviewer diagnostics"
}
```

### Allowed Status Values
- `pending`: Not started.
- `in_progress`: Currently assigned to an active container / worker agent.
- `blocked`: Waiting on an unmet dependency or human clarification.
- `review`: Implementation complete, pending automated/peer review.
- `done`: Verified, committed, and merged into project baseline.

### Access & Mutation Rules
- **Single Source of Truth**: All master task states, specifications, requirements, and scratch notes live in `progress.json`. Redundant localized task files are eliminated to avoid desynchronization.
- **Worker Concurrency & Boundary**: Worker agents update `status` and `notes` fields in `progress.json` using atomic `jq`.
- **Serial Execution**: Tasks are processed strictly top-to-bottom respecting `depends_on` constraints.

---

## 🚀 Setup & Usage

### Prerequisites
- Python >= 3.12
- [PDM](https://pdm-project.org/)
- Docker engine & CLI
- `jq` (available in PATH)

### Install Dependencies

```bash
pdm install
```

### Download the embedding model

The `vector_encoding` service (see [`docker-compose.yml`](docker-compose.yml:96)) does
not download the model at build time. Download it once on the host into
`docker/helpers/vector-model-data`, which is bind-mounted into the container at
`/opt/vector-model`:

```bash
mkdir -p docker/helpers/vector-model-data
pdm run python -c "from huggingface_hub import snapshot_download; snapshot_download(repo_id='Qwen/Qwen3-Embedding-0.6B', local_dir='docker/helpers/vector-model-data', local_dir_use_symlinks=False)"
```

Then start the service and verify readiness:

```bash
docker compose up -d vector_encoding
curl -sS http://127.0.0.1:8080/health
```

To generate an embedding from a memory chunk:

```bash
curl -sS -X POST http://127.0.0.1:8080/encode \
  -H 'Content-Type: application/json' \
  -d '{"text": "file memory chunk to encode"}'
```

`vector-model-data/` is gitignored and not committed.

### Validate Orchestrator

```bash
pdm run python -c "import sys; sys.path.insert(0, '.shared_orchestrator'); import graph; print(graph.app)"
```

### Running Tasks

When executing tasks on a project:
1. Target the project directory: `projects/<project-name>`.
2. Inspect `plan/progress.json` for the next available task.
3. Spawn a clean git worktree / docker environment for the worker.
4. Update task status: `pending` -> `in_progress` -> `review` -> `done`.
