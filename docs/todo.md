# Refactoring Todos

Opportunities identified while implementing the stubs against
[`docs/SPEC.md`](docs/SPEC.md). The goals are **dependency injection**,
**simple OOP**, **DRY**, and **single responsibility**.

## 1. Model creation and configuration (DI / DRY)

- [ ] Extract a single `ModelFactory` / `ModelConfig` abstraction and remove the
  two divergent implementations in [`master_agent.create_chat_model()`](src/master_agent.py:81)
  and [`pipelines.base.create_pipeline_model()`](src/pipelines/base.py:96).
  Today `pipelines` imports `master_agent` (a layering inversion) and provider
  default model names are hard-coded separately from env resolution.
- [ ] Move the `PROVIDER_ENV` / `MODEL_ENV` tuples and the lazy `model` property
  out of each pipeline into a shared base class (`BasePipeline`) or injected
  `ModelFactory`. The same resolution logic is repeated in
  [`task_groomer.py`](src/pipelines/task_groomer.py:64), [`repo_ingestion.py`](src/pipelines/repo_ingestion.py:64),
  [`worker_agent.py`](src/pipelines/worker_agent.py:66), [`review_agent.py`](src/pipelines/review_agent.py:63),
  [`exec_agent.py`](src/exec_agent.py:43), and [`orchestrator_agent.py`](src/orchestrator_agent.py:67).

## 2. Shared pipeline base class (OOP / DRY / SRP)

- [ ] Introduce a `BasePipeline` owning: model lifecycle, `run()`/`build_graph()`
  boilerplate, role prompt loading, error-capture node decorator, and graph
  conditional routing.
- [ ] Replace the duplicated `_route_after_stage` / `_route_after_*` helpers in
  [`task_groomer.py`](src/pipelines/task_groomer.py:602), [`repo_ingestion.py`](src/pipelines/repo_ingestion.py:432),
  [`worker_agent.py`](src/pipelines/worker_agent.py:236), and
  [`review_agent.py`](src/pipelines/review_agent.py:192) with one implementation.
- [ ] Replace the repeated `except Exception as exc: return {"errors": [...]}`
  pattern in every graph node with a shared error-capturing wrapper/decorator so
  node bodies contain only domain logic.
- [ ] Standardize the summary-truncation helpers (currently three near-identical
  `_truncate` / `truncate_summary` implementations) into one shared utility.

## 3. Repository ingestion (SRP / DRY)

- [ ] Remove the duplicated file-reading/eligibility logic in
  [`RepoIngestionPipeline.file_memory_node()`](src/pipelines/repo_ingestion.py:273);
  it should delegate to one method on [`FileMemoryAgent`](src/repository_ingestion/file_memory_agent.py:82)
  (e.g. `create_for_scanned_file`) rather than re-reading bytes, checking binary
  content, and counting lines inline.
- [ ] Consolidate the two independent `_analyze` fallbacks in
  [`RepositoryIngestionAgent`](src/repository_ingestion/agent.py:88) and
  [`FileMemoryAgent`](src/repository_ingestion/file_memory_agent.py:82) into one
  analysis service.
- [ ] Deduplicate folder grouping: `_folder_file_groups` is called in both the
  `file_memory` and `folder_memory` nodes; compute it once and carry it in state
  (or extract a small `FolderTree` value object).
- [ ] Stop recomputing counts in [`build_output()`](src/pipelines/repo_ingestion.py:449);
  the nodes already track created counts. Simplify the state to avoid
  double-counting risk across `created` accumulation.
- [ ] Extract the iterative `create_for_scanned_file` / pre-ingestion cleanup
  policy into an injected `MemoryCleanup` service so the pipeline node only
  orchestrates stage transitions.

## 4. Worker / Review pipelines (DI / OOP)

- [ ] Replace the ad-hoc optional `Executor` callable and
  [`_maybe_execute_commands()`](src/pipelines/worker_agent.py:209) with a proper
  injected `ToolExecutor` interface (file edit, shell, git, container). The worker
  role expects a broad tool surface; a typed executor boundary keeps the pipeline
  testable and matches the role contract.
- [ ] Extract a shared `StructuredPipeline` base for the JSON-payload pipeline
  stages (`prepare`/`execute`/`finalize`) shared by `worker_agent` and
  `review_agent`, and remove duplicate `prepare_node`/`_truncate`/`model` code.
- [ ] Introduce typed request/response dataclasses for worker and review payloads
  instead of passing raw `Dict[str, Any]` through graph state, enforcing the
  SPEC output contracts at the type level.

## 5. CLI wiring (DI / SRP)

- [ ] Replace the lazy in-function imports in [`main.py`](src/main.py:83)
  (`exec_agent`, `storage`, `tools`) with injected factories so the module's
  dependencies are explicit and testable.
- [ ] Replace the `cli_ref` dict closure workaround in
  [`build_cli()`](src/main.py:169) with a small `CliSession` object (or a
  callback the CLI calls on `/project`) to break the circular reference cleanly.
- [ ] Extract a `ProjectResolver` injected into [`Cli`](src/cli/cli.py:105) so
  `/project <# | name>` validates against [`ProjectRepository`](src/storage/projects.py:51)
  instead of storing an unvalidated string.
- [ ] Extract a `QueryService` (task + memory) injected as the `/query` handler
  instead of building stores on the fly in
  [`make_query_handler()`](src/main.py:106); the current default constructs an
  in-memory store, which is surprising for real usage.

## 6. Storage layer (SRP / OOP)

- [ ] Remove the per-module `sys.path.insert` boilerplate (present in nearly every
  source module) by configuring `src` as an importable package root in
  `pyproject.toml` / a shared test conftest. This is duplicated across ~20 files.
- [ ] Split [`storage/sqlite.py`](src/storage/sqlite.py:1) further: keep pure
  connection/PRAGMA handling there and move vector packing helpers
  (`pack_f32_vector`, `unpack_f32_vector`) into a dedicated `storage/vectors.py`.
- [ ] Make `ProjectRepository.resolve_plan_id` explicit about missing projects
  (raise or return `Optional`) instead of silently deriving a slug; callers
  should decide whether an unknown project is an error.
- [ ] Introduce repository interfaces/protocols (`MemoryRepository`,
  `TaskRepository`) so [`memory_tools`](src/tools/memory_tools.py:1) and
  [`task_tools`](src/tools/task_tools.py:1) depend on abstractions rather than
  concrete SQLite classes (enables fakes and cleaner DI).
- [ ] Add embedding + `sqlite-vec` vector storage support (SPEC `memory_embeddings`
  + semantic encoding requirements): an injected `Embedder` client for the local
  vector service and `vec0` virtual table bootstrap via connection hooks. The
  connection hook mechanism exists but no embedder or vec0 table is wired yet.

## 7. Telemetry / logging (SRP)

- [ ] Split [`logger/logger.py`](src/logger/logger.py:254) into single-purpose
  components: `Tracer` (OTel), `LokiSink`, `FileSink`, `TokenUsage`, and a thin
  `TelemetryLogger` facade. The current `TelemetryLogger` mixes OTel setup, Loki
  HTTP pushing, file rotation, and token extraction.
- [ ] Remove the module-global singleton (`get_telemetry`/`set_telemetry`) in
  favor of injecting `TelemetryLogger` into pipelines/agents. The new pipelines
  currently emit no telemetry at all despite the SPEC telemetry requirements.
- [ ] Replace file-based log rendering with structured Loki stream records including
  the `agent` label required by the SPEC (currently only an `app`/`component`
  label is sent).

## 8. Orchestrator execution flow (SRP / DI)

- [ ] The orchestrator loop only runs the `fetch_tasks` → `orchestrate` LLM stages;
  the SPEC execution flow steps for provisioning a workspace/container, running the
  worker pipeline, and handing off to the review pipeline are not yet implemented.
  Introduce injected `WorkspaceProvisioner`, `ContainerProvisioner`,
  `WorkerRunner`, and `ReviewRunner` services so the orchestrator graph stays a
  thin deterministic coordinator.
- [ ] Reuse `parse_pending_tasks` / pending-task providers from the orchestrator in
  the task tools rather than duplicating task parsing logic.

## 9. Testing (DRY / coverage)

- [ ] Add unit tests for the newly implemented modules: storage (schema/migrations/
  sqlite/memory_store/task_store/projects), tools, `exec_agent`, repository
  ingestion, `repo_ingestion`/`worker_agent`/`review_agent` pipelines, and the
  new `main.py` agent/query handlers.
- [ ] Add a shared `ScriptedModel` test double (currently duplicated in
  [`tests/test_task_groomer.py`](tests/test_task_groomer.py:85),
  [`tests/test_master_agent.py`](tests/test_master_agent.py:20), and
  [`tests/test_orchestrator_agent.py`](tests/test_orchestrator_agent.py:25))
  into `tests/conftest.py`.
