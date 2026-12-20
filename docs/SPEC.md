# .shared_orchestrator_mk2 — Specification

## CLI interaction

Use [`prompt_toolkit`](https://python-prompt-toolkit.readthedocs.io/) as the Python CLI layer because it supports multiline input and interactive editing.

The CLI shall support these command forms:

- `/<agent> <prompt>` — send a prompt directly to a sub-agent for testing and targeted work.
- `/project <# | name>` — switch the active project.
- `/query <task_id | memory> <prompt>` — query a task record or memory with a prompt.
- `/execute` or `/run` — start work on the current project.
- `/exit` or `/die` — quit the CLI.

## Master Agent

The master agent is the only human-facing agent and owns high-level coordination.

### ROLE.md location

[`/.shared_orchestrator_mk2/master_agent/ROLE.md`](.shared_orchestrator_mk2/master_agent/ROLE.md)

### ROLE.md contents

- Purpose: human-facing control plane for the software factory.
- Responsibilities:
  - keep active context minimal
  - delegate preprocessing and execution to sub-agents whenever possible
  - use tools to inspect, summarize, and preprocess large files instead of loading them directly into context
  - do not start work on a project until the final spec has been approved
- Priorities:
  1. minimize active context
  2. delegate to sub-agent if a sub-agent fits the purpose
  3. wait for final spec approval before initiating project work

### Tools

Tools are the only way the master agent acts on the repository or delegates
work to a subsystem. The master agent is a tool-calling LangGraph loop: when
the model returns structured tool calls, the graph routes them to the tool node
and feeds the tool results back to the model until a text reply is produced.

#### Attachment

- Tools are LangChain `BaseTool` instances assembled by
  [`build_master_tools()`](src/tools/master_tools.py:36) in
  [`src/tools/master_tools.py`](src/tools/master_tools.py:1).
- [`default_tools()`](src/master_agent.py:78) returns that registry and
  [`MasterAgent`](src/master_agent.py:136) binds it to the chat model with
  `model.bind_tools(tools)` before compiling the graph. Without bound tools the
  model cannot emit structured tool calls and may print tool markup as text.
- Each tool exposes a JSON schema derived from its Pydantic `args_schema`. The
  model only sees registered tools; an unknown tool name receives an explicit
  "not available" `ToolMessage` instead of crashing the turn.
- Callers may replace or extend the tool set by passing `tools=[...]` to
  `MasterAgent`. Tools return strings (JSON strings for structured results);
  failures are returned as text so the conversation stays interactive.

#### Tool categories

- file tools — `read_file`, `list_files`, `search_text`, `write_file`; paths are
  confined to the repository root and `write_file` rejects `projects/**` because
  the orchestrator owns project mutations.
- CLI entrypoint tools — `run_pipeline` runs
  `src/pipelines/<pipeline>.py --project <id>` for the MCP layer 1 pipelines
  (`task_groomer`, `repo_ingestion`, `worker_agent`, `review_agent`,
  `merge_agent`), and `run_agent` runs `src/exec_agent.py <role>.agents.md` for
  the layer 2 roles.
- shell, git, and docker tools — `execute_command`, `docker_exec`, `git_status`,
  `git_diff`, `git_commit`, `git_create_branch`, `git_create_worktree`, and
  `git_remove_worktree`. Merges are not performed with these: the orchestrator
  delegates them to `merge_agent` (`git_merge`, `git_delete_branch`). These are
  privileged and remain subject to the role prompt restrictions (no direct
  worker execution, no project file writes).
- progress tool — `todo_write` records the master agent's structured todo list
  for multi-step work.

#### Loop bounds and recovery

- A single user turn may execute many tool calls before the model replies. The
  master agent runs with a recursion limit of 80 (`DEFAULT_RECURSION_LIMIT`) so
  multi-step investigations and pipeline delegations complete in one turn.
- A turn that still hits the limit stops mid-loop with an `AIMessage` whose
  `tool_calls` have no matching `ToolMessage`. Before the next turn, the master
  agent appends synthetic aborted `ToolMessage`s for every unanswered call so
  the checkpointed history stays valid for the provider.

## Orchestrator Agent

The orchestrator agent owns execution after the final spec has been approved.

### Responsibilities

- consult `task_manager` to identify work that is ready to delegate
- perform a final achievability review before starting a task
- verify unit tests are not failing before work begins
- record any pre-existing test failures before proceeding
- check whether the repository is clean before work begins
- commit any existing repository changes with a descriptive commit when needed
- request task-relevant memories before delegating work
- provision a git workspace for the worker
- provision a docker container with the workspace and packages volume mounted
- run an interactive prompt with a worker agent inside the container environment
- hand completed work to a review agent for validation
- inspect the worker diff and the reviewer result and decide whether the task
  is satisfied
- delegate the approved merge and workspace cleanup to the merge agent
- record the merged task as `done` and summarise the merged change in memory

### Execution flow

1. identify a task that is ready to delegate
2. review the task for feasibility
3. check unit tests and record any pre-existing failures
4. check repository cleanliness and commit outstanding changes if required
5. retrieve relevant memories for the task
6. create the worker workspace and container
7. delegate execution to the worker agent
8. pass the result to the review agent
9. **decide** — the orchestrator reads the reviewer payload and the diff itself
   and makes the merge decision; the reviewer verdict is input, not an order
10. on approval, delegate the merge to the merge agent, then set the task to
    `done` and record a memory summary
11. continue only after the merge succeeds or a blocking issue is recorded

### Merge ownership

Merging is the orchestrator's decision. The orchestrator may read the worker
diff and the reviewer payload, but it delegates the mechanical merge to
`merge_agent`, which merges the task branch, removes the worktree, deletes the
merged branch, and reports the merge commit sha. The orchestrator never merges
unreviewed work and never merges a task whose diff it has not inspected.

### LangGraph shape

The orchestrator agent is a deterministic LangGraph application. It alternates
between two stages:

1. `fetch_tasks` — read ready pending tasks from the SQLite plan store
   (`PlanStore.get_pending_tasks`, `ready_only=True`); the task manager model is
   only used when no pending-tasks provider is injected.
2. `orchestrate` — run the `orchestrator` role with its tool set bound and loop
   until the model stops calling tools, so it can reach `run_pipeline`,
   `run_agent`, git, and container tools.

After the `orchestrate` stage the graph returns to `fetch_tasks`. The loop stops
when:

- there are no pending tasks left,
- the number of pending tasks is unchanged from the previous iteration
  (circuit breaker),
- the configured maximum iteration count is reached, or
- any stage records an error.

### CLI integration

`/execute` or `/run` pauses the master-agent conversation and launches the
orchestrator, streaming its output to the terminal. When the orchestrator exits
or is interrupted with `Esc` or `Ctrl-C`, the interactive conversation resumes.
If the orchestrator exits cleanly, the master agent is prompted for a brief
one-paragraph summary of the completed work based on the orchestrator stdout.

## MCP layer 1

Layer 1 provides heavy-weight custom LangGraph pipelines that combine Python scripts with LLMs for parsing, filtering, and reformatting.

### Available pipelines

- `task_groomer` — transforms a high-level task into a worker-ready task list.
- `repo_ingestion` — converts a repository into semantic file and folder memories.
- `worker_agent` — executes task work inside a workspace and container.
- `review_agent` — validates worker output against the task and repository state.
- `merge_agent` — merges orchestrator-approved task work and tears down the workspace.

### `task_groomer`

#### Graph stages

1. `expound` — expand a high-level request into a structured brief containing user stories, functional requirements, design decisions, and acceptance criteria from the perspective of a senior software developer.
2. `chunk` — split the brief into specific subtasks with clear start/stop boundaries, explicit ownership, and enough detail for a worker agent to know when to begin and stop. This stage shall not read files or fetch additional context. Because the chunker output is parsed by Python, the pipeline requires a single top-level JSON array of complete chunk objects and retries the chunker (up to 3 attempts) with a parse-error reminder until the response parses and validates.
3. `groom` — enrich each subtask with the relevant memories, files, API changes, tests, and dependencies needed for implementation. This stage may read files and retrieve context.

#### Parallel grooming

The `groom` stage fans each chunk out to an independent node and processes at
most **five** chunks concurrently (`DEFAULT_GROOM_CONCURRENCY`, configurable via
`max_concurrency` and applied as the LangGraph `max_concurrency` config value).
A `max_concurrency` below 1 is rejected.

#### Task persistence

As each groomed task returns, the pipeline commits it to the task manager
(`PlanStore`, resolved through the project's `plan_id`) in **`review`** status so
the human can inspect it before execution. Task persistence is enabled by
default and can be disabled with `persist_tasks=False`. Each commit preserves
groomed detail beyond the core columns in task metadata, while `id`, `order`,
`depends_on`, and `status` are stored on the task row.

#### Semantic memory injection

- `expound`: inject project-level semantic memories and any task-related memories that clarify scope, prior decisions, and acceptance criteria.
- `chunk`: inject only compact planning memories needed to preserve naming, ordering, and task boundaries; do not inject file-level detail.
- `groom`: immediately before grooming each individual task, the pipeline shall invoke the `memory_manager` agent and ask it for active file memories related to that specific task. The returned memories are passed to the groomer agent as a dedicated context message placed directly after the system prompt and before the user task payload. Also provide a compact summary of existing tasks and the other tasks currently being groomed so the stage can avoid overlapping work.

#### Output contract

- `ok`: boolean
- `error`: optional error message
- `results`: array of task objects (each groomed task carries `status: "review"`)


### `repo_ingestion`

#### Purpose

`repo_ingestion` is a heavy-weight LangGraph pipeline for converting a repository into semantic file and folder memories.

#### Pre-ingestion cleanup

Before starting a new ingestion run, the pipeline shall ask the `memory_manager` to wipe all existing `file` and `folder` memories for the target project.

#### Graph stages

1. `scan` — recursively identify all files and folders that are not `.gitignored`.
2. `file_memory` — process files from deepest nested path to shallowest path. If a file is below the configured size and line thresholds, read it into an LLM prompt and produce a JSON chunk with `name`, `dependencies`, `api`, and `description`. The pipeline shall never send large blobs, binary objects, or oversized JSON files to the summarizing agent. If a folder contains more than 35 files, skip per-file memory creation in that folder and create only a folder memory from the head of the file list.
3. `folder_memory` — after all files in a folder are parsed, use an LLM to create a `folder` memory with `name` and `description`. The prompt shall include the memories created for all child folders and direct child files so the folder can be summarized without loading full repository context.

#### Output contract

- `ok`: boolean
- `error`: optional error message
- `count`: number of records created

### `worker_agent`

#### Purpose

`worker_agent` performs implementation work for a selected task inside the provisioned workspace and Docker container.

#### Responsibilities

- receive the selected task, workspace, container, and task-relevant context
- execute a broad range of tool requests inside the container environment
- make repository changes required by the task
- write or update files, run commands, and gather task-specific evidence
- emit structured execution feedback for review

#### Tool binding

`execute` binds the `worker` role tool set rooted at the task workspace and
loops until the model stops calling tools, so the worker can edit files, run
commands, use the container, and commit inside the worktree.

#### Output contract

- `ok`: boolean
- `error`: optional error message
- `summary`: terse summary of work completed
- `results`: optional task execution payload

### `review_agent`

#### Purpose

`review_agent` validates the worker's result before the work is accepted.

#### Responsibilities

- inspect the task, workspace, container, diff, and validation output
- verify the work satisfies the task requirements and acceptance criteria
- reject incomplete or incorrect work with actionable feedback
- approve work only when the task is complete and validation succeeds
- return the final review decision for the orchestrator

#### Tool binding

`review` binds the `reviewer` role tool set rooted at the task workspace
(read-only files, git inspection, `execute_command`, `create_memory`,
`update_task`, `set_task_status`; no file writes or commits) and loops until the
model stops calling tools.

#### Output contract

- `ok`: boolean
- `error`: optional error message
- `summary`: terse summary of review outcome
- `results`: optional review payload

### `merge_agent`

#### Purpose

`merge_agent` executes an orchestrator-approved merge and tears down the task
workspace. The orchestrator owns the decision; this pipeline performs the git
mechanics and will not run without an explicit approval decision.

#### Graph stages

1. `prepare` — normalize the task, repository workspace, task branch, base
   branch, and approval decision. Fails when no approval decision is present.
2. `merge` — run the `merge` role with the merge role tool set bound
   (`git_merge`, `git_remove_worktree`, `git_delete_branch`, `git_status`,
   `git_diff`, `execute_command`).

#### Input payload

`task`, `workspace` (the project repository root, not the worktree), `branch`,
`base_branch`, `decision` (`approve`), and optional `review`.

#### Output contract

- `ok`: boolean
- `error`: optional error message
- `summary`: terse summary of the merge
- `results`: `merge_commit_sha`, `merged_files`, `merged`, `branch`,
  `base_branch`, `workspace`

## MCP layer 2
Layer 2 exposes low-level data interaction agents to the master agent.

### Available agents

- `task_manager` — wraps the plan/task store in [`/.shared_orchestrator/plan_store.py`](.shared_orchestrator/plan_store.py:1).
- `memory_manager` — wraps the memory store and curation logic in [`/.shared_orchestrator/store.py`](.shared_orchestrator/store.py:1) and [`/.shared_orchestrator/memory_agent.py`](.shared_orchestrator/memory_agent.py:1).

### Shared API expectations

- Inputs shall be terse human-readable prompts.
- An input may include a prompt plus a data array when the agent needs to iterate the prompt over multiple items.
- Outputs shall be terse human-readable responses.
- Each output shall include:
  - `ok`: boolean
  - `error`: optional error message
  - `summary`: required terse summary of actions taken, limited to 350 characters
  - `results`: optional polymorphic return body for query responses

### `task_manager`

#### Responsibilities

- create, update, reorder, replace, delete, and validate plans and tasks
- read plan/task state for the active project
- execute direct SQL only when explicitly requested for debugging or migration work

#### Expected prompt patterns

- plan/task retrieval
- plan/task mutation
- validation and repair
- SQL/debugging requests

### `memory_manager`

#### Responsibilities

- create, update, query, and list memories
- curate candidate memories from logs
- manage memory provenance and update lineage
- expose memory retrieval with minimal context
- support memory-type targeting with an enum of `file`, `folder`, and `task`
- prefer non-stale memories unless stale memories are explicitly requested

#### Expected prompt patterns

- memory lookup and summarization by type
- log-based memory curation
- provenance and lineage inspection
- prompt wrapping for minimal-context execution

### Role tool sets

Roles invoked through [`src/exec_agent.py`](src/exec_agent.py:1) receive the tool
set that matches their `agents.md` contract. Tools are resolved by
[`resolve_role_tools()`](src/tools/role_tools.py:1), bound to the chat model,
and run through the shared tool loop in [`src/tool_loop.py`](src/tool_loop.py:1).

- `task_manager` — `get_plan`, `list_plans`, `upsert_plan`, `upsert_tasks`,
  `update_task`, `set_task_status`, `delete_task`, `pending_tasks`,
  `validate_plan`, `execute_sql`, plus read-only file tools.
- `memory_manager` — `create_memory`, `update_memory`, `query_memory`,
  `delete_memories_by_type`, `inspect_provenance`, `memory_summary_by_type`,
  `execute_sql`, plus read-only file tools. Structured JSON content is embedded
  from its leaf values only; keys and punctuation are never sent to the encoder.
- `worker` — file tools (including `write_file`), git tools, `execute_command`,
  `docker_exec`, `create_memory`, `query_memory`, and `todo_write`.
- `reviewer` — read-only file tools, git inspection, `execute_command`,
  `create_memory`, `update_task`, and `set_task_status` (no file writes or
  commits).
- `merge` — `git_status`, `git_diff`, `git_merge`, `git_remove_worktree`,
  `git_delete_branch`, and `execute_command`.
- `repo_ingestion` — read-only file tools and memory persistence/query tools.
- `task_expounder` — `query_memory` only; it must not read files.
- `task_chunker`, `task_groomer`, `file_summary` — no tools; their role prompts
  explicitly forbid tool use and file access, so they run as single-shot
  completions.
- `orchestrator` — the full master tool set (file tools, `run_pipeline`,
  `run_agent`, git tools, `execute_command`, `docker_exec`, `todo_write`), with
  the `worker` role additionally allowed on `run_agent` so implementation work
  is delegated rather than performed directly.

The layer-1 pipelines bind the same role tool sets: `worker_agent` binds
`worker`, `review_agent` binds `reviewer`, and `merge_agent` binds `merge`,
each rooted at the task workspace. `src/role_loop.py` is the shared helper for
that binding and loop.

The loop stops when the model returns a reply without tool calls, or raises
after a bounded number of rounds (default 100; the orchestrator exposes `--max-tool-rounds`). A pass that exhausts its tool budget halts recoverably instead of failing the run.

## Telemetry

Telemetry is verbose by default and should be treated as an audit trail for orchestrator activity.

### Goals

- log every prompt and every result verbatim whenever practical
- keep the logs useful for debugging, replay, and review
- avoid dumping full conversation transcripts except for the master agent and orchestrator agent
- keep the logging model aligned with [`/.shared_orchestrator/telemetry.py`](.shared_orchestrator/telemetry.py:1)

### Dependency injection

- telemetry shall be injected into pipelines and agents; there is no module-global telemetry singleton
- `TelemetryLogger` is an abstract facade owning record construction, span helpers, and LLM instrumentation
- `LokiTelemetryLogger` is the concrete backend that pushes every record to Loki via `LokiSink`
- telemetry is Loki-only: there is no file sink and no disk persistence of telemetry records
- `resolve_telemetry` builds a Loki logger scoped with `loki_url`, `default_agent`, and `default_stream`; it never writes to disk
- every pipeline CLI entrypoint, the main agents (`MasterAgent`, `OrchestratorAgent`), the interactive CLI (`main`), and the generic role runner (`exec_agent`) shall emit structured telemetry records

### Identity model

- every emitted record carries exactly two identity attributes: `trace_id` and `span_id`, both OpenTelemetry ids
- `trace_id` is shared across processes: the initial entrypoint starts a root span and exports the W3C `TRACEPARENT` (and `TRACESTATE`) header to the environment; child processes inherit and propagate the same `trace_id`
- `span_id` identifies the emitting process span; each process has its own root span id and records the active OTel span id when a span is open
- `orchestrator_runner` forwards the inherited trace context environment to subprocesses
- `--loki-url` lets any CLI override the Loki endpoint used for telemetry

### LLM request capture

- every LLM request shall emit an `llm_request` telemetry record
- each `llm_request` record shall include the `agent` label, the model name as a `model` attribute, `input_tokens`, `output_tokens`, `total_tokens`, `cached_tokens`, `duration_ms`, and truncated prompt/response text for cost validation
- agent lifecycle records (`agent_start`, `agent_complete`, `agent_turn`, `agent_reply`) shall include the model name as a `model` attribute

### LLM metrics (Tempo attributes → Mimir)

- every LLM request shall also emit OpenTelemetry metrics through `MetricsRecorder`
- metrics are low-cardinality and exported over OTLP (Alloy `:4317` → Mimir via `/otlp`)
- `llm.tokens` counter (`{token}`) with attributes `agent.name`, `gen_ai.request.model`, `gen_ai.system` (provider), `stream`, `project`, and `gen_ai.token.type` (`input` | `output` | `cached`)
- `llm.request.duration` histogram (seconds) with the same base attributes
- `llm.request.count` counter with the same base attributes plus `status` (`ok` | `error`)
- metric attributes must never include `trace_id`, `span_id`, prompts, or response text

### Loki

- all telemetry should be sent to Loki; file-based logs are purged
- Loki records should use the application name `agentic`
- each Loki stream shall carry the `agent` label in addition to `app`/`component`
- structured records shall be emitted as JSON lines so token counts and trace identifiers are queryable

### Pipeline entrypoint identity

- `TelemetryLogger` accepts `default_agent` and `default_stream` so an injected
  logger can tag records without every call site repeating the label
- every pipeline CLI passes its entrypoint name as both `stream` and
  `entrypoint`; lifecycle records (`pipeline_start`, `pipeline_complete`,
  `pipeline_error`) shall carry these fields so pipelines never appear under the
  `orchestrator` stream
- pipeline stage records shall use the pipeline entrypoint as their `stream`
  and `entrypoint` field, while the `agent` label keeps the pipeline name
- agents outside a pipeline keep their role label as `agent` and default to the
  `orchestrator` stream unless they declare their own `stream`

### Expectations

- prompts, agent responses, and task results should be written verbatim unless they would reproduce an entire conversation transcript
- the master agent and orchestrator agent should log every tool call and every output token
- token logs should include input tokens, output tokens, and cached tokens for cost tracking
- telemetry should favor completeness over size optimization at this stage

## Database layer

The database layer shall use the primary SQLite store defined in [`/.shared_orchestrator/store.py`](.shared_orchestrator/store.py:1).

### Goals

- provide deterministic first-run bootstrap
- support checked, versioned schema migrations
- enforce foreign keys and WAL mode for file-backed databases
- keep the schema aligned with orchestrator planning, memory, and project data

### Database file

- default database filename: `orchestrator.db`
- default location: `db/agentic.db`
- `AGENTIC_DB_PATH` may override the location
- `:memory:` may be used for transient runtime and tests

### Schema

The schema shall include:

- `schema_migrations`
- `memories`
- `memory_embeddings`
- `memory_provenance`
- `memory_update_lineage`
- `plans`
- `tasks`
- `task_dependencies`
- `task_notes`
- `plan_migration_provenance`
- `projects`

### Runtime expectations

- enable `PRAGMA foreign_keys = ON`
- use `PRAGMA journal_mode = WAL` for file-backed databases
- use `PRAGMA synchronous = NORMAL` for file-backed databases
- keep `temp_store` in memory
- apply migrations atomically and validate migration checksums
- expose the schema through SQLite connection hooks so higher-level agents can load extensions such as `sqlite-vec`

### Semantic vector encoding

- the default Hugging Face embedding model shall be `Qwen3-Embedding-0.6B`
- the embedder should run as a background Docker container when possible
- semantic objects should be encoded with a locally available model before persistence
- vectors are stored as L2-normalized little-endian float32 (`quantization = "float32"`,
  `dimensions * 4` bytes per vector); no dimension truncation is applied

## Application file structure

The repository shall keep source code under [`/src/`](src/) and keep the top level free of application implementation files.

### Recommended top-level layout

- [`/src/`](src/)
  - [`master_agent.py`](src/master_agent.py)
  - [`orchestrator_agent.py`](src/orchestrator_agent.py)
  - [`tool_loop.py`](src/tool_loop.py) — shared tool-call execution loop
  - [`role_loop.py`](src/role_loop.py) — role tool-set binding + loop helper
  - [`logger/`](src/logger/)
    - [`logger.py`](src/logger/logger.py)
  - [`storage/`](src/storage/)
    - [`__init__.py`](src/storage/__init__.py)
    - [`schema.py`](src/storage/schema.py)
    - [`migrations.py`](src/storage/migrations.py)
    - [`sqlite.py`](src/storage/sqlite.py)
  - [`roles/`](src/roles/)
    - one [`<role>.agents.md`](src/roles/) file per unique agent
  - [`pipelines/`](src/pipelines/)
    - all [`MCP layer 1`](.shared_orchestrator_mk2/SPEC.md:66) pipelines
  - [`tools/`](src/tools/)
    - [`memory_tools.py`](src/tools/memory_tools.py)
    - [`task_tools.py`](src/tools/task_tools.py)
  - [`nodes/`](src/nodes/)
  - [`repository_ingestion/`](src/repository_ingestion/)
- [`/db/`](db/)
  - [`agentic.db`](db/agentic.db)
- [`/docs/`](docs/)
- [`/tests/`](tests/)
- [`/projects/`](projects/)
- [`/docker/`](docker/)
- [`README.md`](README.md)

### Repository policy

- [`/src/`](src/) is the only application-code root
- [`master_agent.py`](src/master_agent.py) and [`orchestrator_agent.py`](src/orchestrator_agent.py) are the two top-level agent entry points
- every unique agent shall have a dedicated [`roles/<role>.agents.md`](src/roles/) file
- [`/pipelines/`](src/pipelines/) shall contain all [`MCP layer 1`](.shared_orchestrator_mk2/SPEC.md:66) pipelines
- [`/tools/`](src/tools/) shall contain task-oriented and memory-oriented support functions
- [`/logger/`](src/logger/) shall own [`logger.py`](src/logger/logger.py)
- [`/storage/`](src/storage/) shall own the SQLite schema, migrations, and database bootstrap logic
- [`/db/`](db/) shall hold the runtime SQLite database file
- the spec should prefer role-driven and responsibility-driven organization over mirroring the current implementation package layout
