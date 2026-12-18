# Refactoring Todos

Opportunities identified while implementing the stubs against
[`docs/SPEC.md`](docs/SPEC.md). The goals are **dependency injection**,
**simple OOP**, **DRY**, and **single responsibility**.

## 1. Model creation and configuration (DI / DRY)

- [x] Extract a single `ModelFactory` / `ModelConfig` abstraction and remove the
  two divergent implementations in [`master_agent.create_chat_model()`](src/master_agent.py:81)
  and [`pipelines.base.create_pipeline_model()`](src/pipelines/base.py:96).
  Today `pipelines` imports `master_agent` (a layering inversion) and provider
  default model names are hard-coded separately from env resolution.
- [x] Move the `PROVIDER_ENV` / `MODEL_ENV` tuples and the lazy `model` property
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

- [x] Split [`logger/logger.py`](src/logger/logger.py:254) into single-purpose
  components: `Tracer` (OTel), `LokiSink`, `FileSink`, `TokenUsage`, and a thin
  `TelemetryLogger` facade. The current `TelemetryLogger` mixes OTel setup, Loki
  HTTP pushing, file rotation, and token extraction.
  - Implemented in [`logger/tracer.py`](src/logger/tracer.py:1),
    [`logger/sinks.py`](src/logger/sinks.py:1),
    [`logger/tokens.py`](src/logger/tokens.py:1), and
    [`logger/telemetry.py`](src/logger/telemetry.py:1); `logger/logger.py` is now
    a thin re-export shim.
- [x] Remove the module-global singleton (`get_telemetry`/`set_telemetry`) in
  favor of injecting `TelemetryLogger` into pipelines/agents. The new pipelines
  currently emit no telemetry at all despite the SPEC telemetry requirements.
  - `TelemetryLogger` is injected into every pipeline (`task_groomer`,
    `repo_ingestion`, `worker_agent`, `review_agent`), the main agents
    (`MasterAgent`, `OrchestratorAgent`), and the generic role runner
    (`exec_agent.run_role`). `ModelBacked._set_telemetry` transparently wraps
    resolved models so every LLM request is captured with token usage, and
    `run_pipeline_cli` logs `pipeline_start`/`pipeline_complete` records.
- [x] Replace file-based log rendering with structured Loki stream records including
  the `agent` label required by the SPEC (currently only an `app`/`component`
  label is sent).
  - `LokiSink` emits JSON bodies with `app`, `component`, `agent`,
    `service_name`, and `project` labels; every LLM request is recorded as an
    `llm_request` event including `input_tokens`, `output_tokens`,
    `total_tokens`, `cached_tokens`, `model`, `duration_ms`, and truncated
    prompt/response text for cost validation.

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

## 10. Logging / telemetry fixtures cleanup

- [ ] Tests currently emit telemetry into the real Loki instance because
  [`resolve_telemetry()`](src/pipelines/base.py:58) defaults to building a live
  `LokiSink` when none is injected. Test runs and ad-hoc CLI invocations have
  polluted Loki with `agent="test pipeline"` and `project` values like
  `proj-1`, `shared`, and `demo` (see the `agent`/`project` label values).
  Make tests inject a no-op or in-memory `RecordingSink` telemetry fixture
  (for example via `tests/conftest.py`) and ensure default telemetry is disabled
  unless a sink is explicitly configured.
- [ ] Add a shared telemetry test fixture in `tests/conftest.py` so tests can
  capture records without touching Loki (currently the `RecordingSink` double
  is defined inside [`tests/test_telemetry.py`](tests/test_telemetry.py:22) and
  the pipeline tests rely on the implicit live default).
- [ ] Clean up the telemetry pollution already written to Loki from local test
  runs (labels `agent="test pipeline"` and non-production `project` values), or
  namespace test telemetry under a dedicated `env="test"` label so it can be
  filtered out in Grafana.
- [ ] Review telemetry fixture lifecycle: ensure `TelemetryLogger`/sink objects
  are injected per run (no leakage between tests) and that OTel tracing setup
  does not initialize a global provider during unit tests.
- [ ] Decide and document the production default for telemetry sinks in
  [`docs/SPEC.md`](docs/SPEC.md:240) (live Loki vs. opt-in vs. no-op in tests)
  and cover that default with a test.

## 11.  Safety
- [] we should have a structured store for projects.  containing their

## 12. Reduce exposed API surface area

Large public APIs are a major stumbling block for agents and cause significant
context creep when memories and prompts must describe every exported symbol.
Prefer private helpers and narrow module boundaries.

- [ ] Audit each module in `src/` and convert helpers to private
  (underscore-prefixed) functions/methods unless a symbol is used outside the
  module. Keep `__all__` / module exports to the true public interface.
- [ ] In [`src/pipelines/base.py`](src/pipelines/base.py:1), stop re-exporting
  general helpers used by individual pipelines (e.g. `ensure_list`,
  `unique_strings`, `prefer`, `parse_json_response`); move them into a
  dedicated helper module that only the callers that need them import.
- [ ] Narrow pipeline module surface area ([`task_groomer.py`](src/pipelines/task_groomer.py:1),
  [`repo_ingestion.py`](src/pipelines/repo_ingestion.py:1),
  [`worker_agent.py`](src/pipelines/worker_agent.py:1),
  [`review_agent.py`](src/pipelines/review_agent.py:1)): expose only the CLI
  `main()` and `run_pipeline()` entrypoints; mark prompt builders, normalizers,
  and validators private or relocate them to helper files.
- [ ] Review `src/storage`, `src/tools`, `src/repository_ingestion`, and
  `src/logger` packages for over-exported symbols; update `__init__.py` files
  to re-export only the intended public API.
- [ ] Add this rule to `AGENTS.md` (done) and ensure new code follows it; add a
  lint/review check that flags unused or overly broad public exports.