# 0009 — Telemetry invocation contract, role taxonomy, and metric catalogue

- **Status:** accepted
- **Date:** 2026-12-20
- **Scope:** `src/logger/`, execution primitives (`src/tool_loop.py`, `src/role_loop.py`,
  `src/model_factory.py`, `src/runtime/`), application entrypoints and pipelines,
  and the LGTM stack under `docker/observability/`
- **Related:** `docs/SPEC.md` (Telemetry), `plans/observability-dashboard-plan.md`,
  `docs/decisions/0001-run-registry-contracts.md`

## Context

The local LGTM stack (Loki, Grafana, Tempo, Mimir, Alloy) is running and
receives OTLP metrics through Alloy. A baseline audit on 2026-12-20 found:

- Only three LLM metric instruments exist: `llm.tokens`, `llm.request.duration`,
  and `llm.request.count`, defined in `src/logger/metrics.py`.
- Mimir stores them under Prometheus names that differ from the OTel names:
  `llm_tokens`, `llm_request_count`, `llm_request_duration_bucket`,
  `llm_request_duration_count`, `llm_request_duration_sum`. There is **no**
  `_total` suffix on counters; dots become underscores.
- Mimir series currently carry `job="unknown_service:python"` and a random
  per-process `instance` UUID. The metrics meter provider is created without an
  OTel `Resource`, so service identity is missing and series cardinality grows
  with every short-lived CLI process.
- The existing metric attributes are `agent_name`, `gen_ai_request_model`,
  `gen_ai_system`, `gen_ai_token_type`, `stream`, `project`, and `status`.
  There is no normalized `role`, `entrypoint`, `stage`, `tool`, or bounded
  error type.
- The `agent` attribute mixes roles and pipelines (`worker_agent`,
  `review_agent`, `merge_agent`, `task_groomer`, `repo_ingestion` alongside
  `master`, `orchestrator`, `task_manager`, `memory_manager`).
- Tool calls are only reported through a callback receiving `(name, args,
  result)` in `src/tool_loop.py`. There is no duration, status, error
  classification, result size, round index, or call index.
- There is no `invocation_id` joining the model requests and tool calls of one
  role execution.
- Tempo span metrics (`traces_spanmetrics_*`) carry only `service`, `span_name`,
  `span_kind`, and `status_code`; there are no role/tool/stage dimensions.
- `MetricsRecorder` exports every 15 seconds and short-lived CLI processes never
  flush or shut down the meter provider, so metrics can be lost on exit.

These gaps make the requested dashboards (tokens/duration/counts by role, tool
frequency, ordered tool calls per invocation, role success rate) impossible to
build reliably.

## Decision

### 1. Role taxonomy is a closed set

Telemetry records and metrics carry a normalized `role` attribute from a closed
set. Unknown or missing values map to `other`, never to the raw `agent` string.

| Role | Sources |
|---|---|
| `master` | `src/master_agent.py` |
| `orchestrator` | `orchestrate` stage in `src/orchestrator_agent.py` |
| `task_manager` | `fetch_tasks` stage and `exec_agent` task_manager role |
| `task_expounder` | `expound` stage in `src/pipelines/task_groomer.py` |
| `task_chunker` | `chunk` stage in `src/pipelines/task_groomer.py` |
| `task_groomer` | `groom_chunk` stage in `src/pipelines/task_groomer.py` |
| `memory_manager` | memory-manager model calls |
| `worker` | `worker_agent` pipeline and `exec_agent` worker role |
| `reviewer` | `review_agent` pipeline and `exec_agent` reviewer role |
| `merge` | `merge_agent` pipeline and `exec_agent` merge role |
| `file_summary` | repository ingestion file/folder summarization |
| `other` | anything else |

The existing `agent` label remains for backwards compatibility. `role` is added
alongside it; the two are not interchangeable.

### 2. Invocation is the unit of role execution

An **invocation** is one logical execution of a role: it begins with a prompt or
task context and ends with a final reply, structured decision, or terminal
error. For tool-using roles the full tool loop is one invocation; each model
call inside the loop is one LLM request and each tool execution is one tool
call.

- `exec_agent.run_role` = one invocation.
- `role_loop.run_role_loop` = one invocation around the full tool loop.
- A pipeline stage that calls a role = one invocation tagged with `role` and
  `stage`.
- Orchestrator `fetch_tasks` and `orchestrate` nodes = one invocation each per
  iteration.
- Master `send` = one invocation per turn.
- Repository ingestion `file_summary` calls = one invocation per file/folder
  summary, plus aggregate stage metrics for ingestion throughput.

### 3. Identity and low-cardinality rules

- `trace_id` and `span_id` keep their current OTel meaning and W3C
  `TRACEPARENT` propagation.
- `invocation_id` is minted per invocation and is carried in logs, trace/span
  attributes, and invocation metrics' log records.
- `run_id` is read from `runtime.run_context.get_current_run_id()` when present
  and carried in logs and trace/span attributes.
- **Never** put `invocation_id`, `run_id`, `task_id`, prompts, responses, tool
  args, result text, file paths, or raw exception messages in Prometheus metric
  labels or Loki stream labels. They live in the JSON log body and span
  attributes only.
- Loki stream labels are limited to `app`, `component`, `agent`,
  `service_name`, `project`, plus the newly added bounded `role`.
- `error.type` is a bounded enum: `provider_error`, `timeout`, `rate_limit`,
  `context_limit`, `parse_error`, `tool_error`, `unknown_tool`,
  `budget_exceeded`, `database_error`, `validation_error`, `unknown`.
- Dashboards must aggregate ignoring `instance` and `job` unless specifically
  displaying per-process diagnostics.

### 4. Metric instruments

OTel instrument names (Mimir stores dots as underscores, no `_total` suffix):

- `agent.invocation.count` — counter, base attributes + `status`.
- `agent.invocation.duration` — histogram (s), base attributes + `status`.
- `agent.invocation.tokens` — histogram (tokens), `gen_ai.token.type`
  (`input`, `output`, `cached`, `total`).
- `agent.invocation.llm_requests` — histogram (count).
- `agent.invocation.tool_calls` — histogram (count).
- `llm.tokens` — existing counter, base attributes + `gen_ai.token.type`.
- `llm.request.count` — existing counter, base attributes + `status` +
  `error.type` when failed.
- `llm.request.duration` — existing histogram (s), base attributes.
- `llm.request.tokens` — histogram (tokens), `gen_ai.token.type`.
- `tool.call.count` — counter, base attributes + `tool.name`, `status`,
  `error.type`.
- `tool.call.duration` — histogram (s), base attributes + `tool.name`,
  `status`.
- `tool.call.result_bytes` — histogram (bytes), base attributes + `tool.name`.
- `tool.loop.budget_exceeded` — counter, base attributes.
- `llm.parse_error` — counter, base attributes + `stage`.
- `agent.error.count` — counter, base attributes + `error.type`.
- `pipeline.run.count` / `pipeline.run.duration` — pipeline status and
  duration.
- `stage.run.count` / `stage.run.duration` — stage status and duration.
- `retry.count` — counter, base attributes + `stage`, `reason`.

Base attributes are `role`, `agent.name`, `gen_ai.request.model`,
`gen_ai.system`, `stream`, `project`, `entrypoint`, `pipeline`, `stage` (only
non-empty values are set).

The meter provider is configured with an OTel `Resource` carrying
`service.name` and `service.namespace="agentic"`.

### 5. Trace and span model

- Keep the root `agentic.trace` span.
- Add an `agent.invocation` span with `agent.role`, `agent.name`,
  `agent.invocation_id`, `project`, `pipeline`, `stage`, `model`, `status`, and
  aggregate token/duration/request/tool attributes.
- Add `tool.round` and `tool.call` spans inside the invocation, carrying
  `round.index`, `call.index`, `tool.name`, `tool.status`, `tool.error_type`,
  `tool.duration_ms`, and `tool.result_bytes`.
- Existing `llm.request` spans gain `invocation_id`, `round.index`, and role
  attributes.

### 6. Flush and lifecycle

Because CLI processes are short-lived and the export interval is 15 seconds,
`MetricsRecorder` exposes `flush()` and `shutdown()` (best-effort, never
 raising). `TelemetryLogger.flush()` and `TelemetryLogger.shutdown()` delegate
to metrics and tracer. Every CLI entrypoint calls `shutdown()` in a `finally`
block before process exit.

### 7. Requested visualizations mapping

| Requested view | Primary source |
|---|---|
| Role token usage per invocation | `agent.invocation.tokens` histogram; `llm.tokens` by role; `invocation_complete` logs |
| Role total execution time per invocation | `agent.invocation.duration` histogram; invocation logs |
| Role execution counts | `agent.invocation.count` |
| Tool call frequency per role | `tool.call.count` |
| Ordered tool calls and calls per LLM invocation | `tool_call` log body fields `invocation_id`, `round_index`, `call_index`, `sequence`; `tool.call` spans; `agent.invocation.tool_calls` histogram |
| Role success/failure rate | `agent.invocation.count{status}`; `agent.error.count{error.type}` |

## Consequences

- Existing `llm.*` metric names and attributes remain valid; new attributes are
  additive. Existing telemetry tests stay meaningful.
- Dashboards use verified Mimir names (`agent_invocation_count`,
  `agent_invocation_duration_bucket`, `tool_call_count`, etc.) and aggregate
  ignoring `instance`/`job`.
- Tool loops gain observable per-round and per-call structure without changing
  tool behavior.
- Short-lived CLI runs must call `TelemetryLogger.shutdown()` or metrics/spans
  may be dropped.
- The `logger` package gains one small invocation module that owns role
  normalization, error classification, invocation id minting, and the
  context-local invocation stack; it does not introduce a telemetry singleton.
