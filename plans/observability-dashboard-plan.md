# Observability & Grafana Dashboard Improvement Plan

**Status:** Draft for approval  
**Scope:** LGTM stack (`docker/observability`), application telemetry, execution instrumentation, and Grafana dashboards  
**Implementation constraint:** This document is a plan only. No application source code is modified by this planning step.

---

## 1. Objective

Make the agentic software factory observable from one Grafana stack with reliable, low-cardinality telemetry for:

- role-based token usage per invocation
- role-based execution duration per invocation
- role-based invocation counts
- tool-call frequency by role
- ordered tool-call sequences and tool calls per LLM invocation
- role success/failure rates

Then extend the metric set to answer performance, reliability, cost, and throughput questions for the factory.

---

## 2. Current State Summary

### 2.1 Observability stack

- Alloy receives OTLP logs/traces/metrics on `:4317` / `:4318` and exports to Loki, Tempo, and Mimir: [`docker/observability/config/alloy.alloy`](../docker/observability/config/alloy.alloy:178).
- Alloy also tails local files and Docker container logs and writes them to Loki, but application telemetry currently uses direct Loki HTTP push through [`src/logger/sinks.py`](../src/logger/sinks.py:40), bypassing Alloy log processing.
- Tempo has span metrics and service graphs enabled and remote-writes them to Mimir: [`docker/observability/config/tempo.yaml`](../docker/observability/config/tempo.yaml:29).
- Mimir stores Prometheus-compatible metrics, but has no recording rules and only 7-day local retention: [`docker/observability/config/mimir.yaml`](../docker/observability/config/mimir.yaml:1).
- Grafana has Loki, Mimir, and Tempo datasources with trace/log/metric links, but only one provisioned dashboard: [`docker/observability/config/grafana/dashboards/local-logs-overview.json`](../docker/observability/config/grafana/dashboards/local-logs-overview.json:1).

### 2.2 Application telemetry

- [`src/logger/metrics.py`](../src/logger/metrics.py:77) emits only three OTel instruments: `llm.tokens`, `llm.request.duration`, and `llm.request.count`.
- Metric attributes are currently `agent.name`, `gen_ai.request.model`, `gen_ai.system`, `stream`, `project`, `gen_ai.token.type`, and `status`. There is no `role`, invocation, pipeline, stage, tool, or error-type dimension.
- The metrics meter provider does not create an OTel `Resource` with `service.name`, and short-lived CLI processes do not call `shutdown_metrics()` before exit. Because the export interval is 15 seconds, short CLI runs risk dropping metrics.
- Tracing has `shutdown_tracing()`, but entrypoints do not call it, so batch spans can also be lost when a process exits quickly.
- [`src/tool_loop.py`](../src/tool_loop.py:42) reports tool calls only through a callback receiving `name`, `args`, and `result`. It records no duration, status, error type, result size, round index, or call index.
- [`src/role_loop.py`](../src/role_loop.py:22) and the pipeline/agent call sites do not create a per-invocation identity. There is no `invocation_id` to join LLM requests, tool calls, token totals, and final status.
- The `agent` label currently mixes pipeline names (`worker_agent`, `review_agent`, `merge_agent`, `task_groomer`, `repo_ingestion`) with role names (`worker`, `reviewer`, `merge`, `task_manager` through `exec_agent`). There is no normalized `role` field.
- The run registry exposes a `run_id` through [`src/runtime/run_context.py`](../src/runtime/run_context.py:41), but telemetry records do not carry it.
- `agent_start`, `agent_complete`, `pipeline_start`, `pipeline_complete`, `stage_start`, and `tool_call` events exist in Loki, but the schema is inconsistent across entrypoints and lacks per-invocation aggregates.

---

## 3. Target Telemetry Contract

### 3.1 Identity model

Preserve existing trace identity and add invocation identity:

| Field | Purpose | Where it may appear |
| :--- | :--- | :--- |
| `trace_id`, `span_id` | Existing distributed trace correlation. | Logs, traces, derived fields. |
| `run_id` | Correlate with the SQLite run registry. | Logs, trace attributes, span attributes; not Prometheus labels. |
| `invocation_id` | One logical role execution; joins LLM requests, tool calls, and aggregates. | Logs, trace attributes, span attributes; not Prometheus labels. |
| `parent_invocation_id` | Optional parent role/agent invocation for delegated work. | Logs and spans. |
| `role` | Normalized bounded role name. | Metrics, logs, trace attributes. |
| `agent` | Existing pipeline/agent identity. Kept for backwards compatibility. | Metrics, logs. |
| `entrypoint`, `stream`, `project`, `model`, `provider`, `stage` | Existing attribution dimensions, standardized. | Metrics and logs; `project` remains the only potentially unbounded existing label and is already used. |
| `status`, `error_type` | Terminal outcome and bounded error classification. | Metrics, logs, spans. |
| `duration_ms` | Wall-clock invocation/stage/tool duration. | Logs and spans; metric histograms use seconds. |
| `input_tokens`, `output_tokens`, `total_tokens`, `cached_tokens` | Existing token accounting. | Logs and spans; metric attributes never include prompt/response text. |

**Cardinality rule:** `invocation_id`, `task_id`, prompts, responses, arguments, and result text must never become Prometheus metric labels or Loki stream labels. They may live in log body fields, structured metadata, and trace/span attributes.

### 3.2 Proposed role taxonomy

Normalize existing agent/pipeline values onto a closed role set. Add a single normalization helper and test it.

| Role | Current source(s) |
| :--- | :--- |
| `master` | [`src/master_agent.py`](../src/master_agent.py:139) |
| `orchestrator` | `orchestrate` stage in [`src/orchestrator_agent.py`](../src/orchestrator_agent.py:402) |
| `task_manager` | `fetch_tasks` stage in [`src/orchestrator_agent.py`](../src/orchestrator_agent.py:364), `exec_agent` task manager role |
| `task_expounder` | `expound` stage in [`src/pipelines/task_groomer.py`](../src/pipelines/task_groomer.py:642) |
| `task_chunker` | `chunk` stage in [`src/pipelines/task_groomer.py`](../src/pipelines/task_groomer.py:672) |
| `task_groomer` | `groom_chunk` stage in [`src/pipelines/task_groomer.py`](../src/pipelines/task_groomer.py:766) |
| `memory_manager` | Memory-manager model calls in [`src/pipelines/task_groomer.py`](../src/pipelines/task_groomer.py:619) |
| `worker` | [`src/pipelines/worker_agent.py`](../src/pipelines/worker_agent.py:125), `exec_agent` worker role |
| `reviewer` | [`src/pipelines/review_agent.py`](../src/pipelines/review_agent.py:169), `exec_agent` reviewer role |
| `merge` | [`src/pipelines/merge_agent.py`](../src/pipelines/merge_agent.py:168), `exec_agent` merge role |
| `file_summary` | [`src/repository_ingestion/file_memory_agent.py`](../src/repository_ingestion/file_memory_agent.py:115), [`src/pipelines/repo_ingestion.py`](../src/pipelines/repo_ingestion.py:396) |
| `other` | Any future role not in the known set; avoids uncontrolled label values. |

### 3.3 Invocation definition

An **invocation** is one logical execution of a role that starts with a prompt/context and ends with a final reply, structured decision, or terminal error. For tool-using roles, the full tool loop is one invocation; each model call inside the loop is an LLM request.

Proposed mapping:

- `exec_agent.run_role` = one invocation.
- `role_loop.run_role_loop` = one invocation around the full tool loop.
- Pipeline stages that call a role = one invocation per stage execution, tagged with `role` and `stage`.
- Orchestrator `fetch_tasks` and `orchestrate` nodes = one invocation each per iteration.
- Master `send` = one invocation per turn.
- `file_summary` per-file calls = one invocation per file summary by default; add a separate aggregate `repo_ingestion` stage summary to avoid querying millions of tiny invocations in dashboards.

### 3.4 Requested metrics mapped to implementation

| Requested visualization | Primary instrumentation | Dashboard source |
| :--- | :--- | :--- |
| Role-based token usage per invocation | `agent.invocation.tokens` histogram; existing `llm.tokens` counter with `role`; `invocation_complete` log event with token totals. | Mimir for averages/distributions; Loki table for exact invocation detail. |
| Role-based total execution time per invocation | `agent.invocation.duration` histogram; invocation start/complete log events. | Mimir histogram; Loki log detail. |
| Role-based execution counts | `agent.invocation.count` counter with `role`, `status`. | Mimir stat/time-series/table. |
| Frequency of tool calls per role | `tool.call.count` counter with `role`, `tool.name`, `status`; existing `tool_call` logs normalized. | Mimir bar gauge/table; Loki for detail. |
| Ordered tool calls by count per LLM invocation | `tool_call` log records plus `tool.call` spans with `invocation_id`, `round_index`, `call_index`, `sequence`, `duration_ms`, `status`; `agent.invocation.tool_calls` histogram and `llm.request.tool_calls` ratio. | Loki table for selected invocation; Tempo trace waterfall; Mimir for ranked distributions. |
| Role success/failure rate | `agent.invocation.count{status}` and `agent.error.count` with bounded `error_type`. | Mimir success-ratio table/time series. |

### 3.5 Proposed metric catalogue

Names below are OTel metric names. **Gate 0 must verify the actual names Mimir exposes after OTLP translation** (for example, dots may become underscores and counters may gain `_total`). All dashboards must be authored after that verification.

#### Requested and core metrics

| Metric | Type | Labels / attributes | Question answered |
| :--- | :--- | :--- | :--- |
| `agent.invocation.count` | Counter | `role`, `agent.name`, `entrypoint`, `pipeline`, `project`, `model`, `status` | Role execution counts and success/fail rate. |
| `agent.invocation.duration` | Histogram, seconds | Same base labels plus `status` | Total execution time per invocation; avg/p95/p99 by role. |
| `agent.invocation.tokens` | Histogram, tokens | `role`, `model`, `project`, `token.type` (`input`, `output`, `cached`, `total`) | Token usage per invocation; average and distribution by role. |
| `agent.invocation.llm_requests` | Histogram, count | `role`, `model`, `status` | Loop depth per invocation. |
| `agent.invocation.tool_calls` | Histogram, count | `role`, `project`, `status` | Tool calls per invocation distribution. |
| `llm.tokens` | Counter | Existing attributes plus `role`, `entrypoint`, `gen_ai.token.type` | Total token usage by role/model/type. |
| `llm.request.count` | Counter | Existing attributes plus `role`, `entrypoint`, `status`, `error.type` | Request volume and LLM error ratio. |
| `llm.request.duration` | Histogram, seconds | Existing attributes plus `role`, `entrypoint`, `status` | LLM latency by role/model. |
| `llm.request.tokens` | Histogram, tokens | `role`, `model`, `token.type` | Token distribution per individual LLM request; context-size trends. |
| `tool.call.count` | Counter | `role`, `agent.name`, `tool.name`, `status`, `error.type`, `pipeline` | Tool frequency per role and tool failure rate. |
| `tool.call.duration` | Histogram, seconds | `role`, `tool.name`, `status` | Tool latency and slow tools by role. |
| `tool.call.result_bytes` | Histogram, bytes | `role`, `tool.name`, `status` | Large tool responses and context bloat. |
| `tool.loop.budget_exceeded` | Counter | `role`, `agent.name`, `project` | Roles exhausting `max_rounds`. |
| `llm.parse_error` | Counter | `role`, `stage`, `pipeline` | Structured-output/JSON parse failures. |

#### Proposed additional metrics for benchmarking and improvement

| Area | Metric | Type | Labels / attributes | Question answered |
| :--- | :--- | :--- | :--- | :--- |
| LLM efficiency | `llm.tokens.per_request` | Derived from `llm.request.tokens` | `role`, `model` | Is context/prompt size growing across roles and rounds? |
| LLM efficiency | `llm.cache.hit` | Derived ratio from `llm.tokens{type="cached"}` / input tokens | `role`, `model` | Cache effectiveness and provider cost savings. |
| LLM efficiency | `llm.cost` | Counter, optional | `role`, `model`, `project` | Actual cost per role/project/day from a pricing configuration. |
| LLM reliability | `llm.request.count{error.type}` | Counter label / bounded error type | `role`, `model` | Provider errors vs timeouts vs context-limit failures. |
| Tool efficiency | `tool.call.calls_per_llm_request` | Derived from `tool.call.count` / `llm.request.count` | `role`, `tool.name` | Which tools cause the most loop amplification? |
| Tool efficiency | `tool.call.unknown` | Counter or `tool.call.count{status="unknown_tool"}` | `role` | Prompt/tool-contract mismatch. |
| Tool efficiency | `tool.call.duplicate` | Counter, if duplicate detection is added | `role`, `tool.name` | Repeated/ineffective calls. |
| Pipeline health | `pipeline.run.count` | Counter | `pipeline`, `project`, `status` | Pipeline success/failure totals. |
| Pipeline health | `pipeline.run.duration` | Histogram, seconds | `pipeline`, `project`, `status` | End-to-end pipeline latency and regressions. |
| Pipeline health | `stage.run.count` | Counter | `pipeline`, `stage`, `status` | Which stage fails or runs most often. |
| Pipeline health | `stage.run.duration` | Histogram, seconds | `pipeline`, `stage`, `status` | Stage-level bottleneck analysis. |
| Orchestration | `orchestrator.iterations` | Histogram, count | `project`, `stop_reason` | How many loops before completion/circuit breaker. |
| Orchestration | `orchestrator.pending_tasks` | Gauge or histogram | `project` | Backlog and progress per iteration. |
| Orchestration | `orchestrator.stop_reason` | Counter | `stop_reason` (`empty`, `no_progress`, `max_iterations`, `error`, `budget`) | Why orchestrator runs stop. |
| Task throughput | `task.status.transition` | Counter | `from_status`, `to_status`, `role`, `pipeline` | Throughput, rework loops, and stuck tasks. |
| Task throughput | `review.decision.count` | Counter | `decision` (`approve`, `reject`), `role`, `model`, `project` | Review acceptance rate and rework pressure. |
| Task throughput | `merge.result.count` | Counter | `merged` (`true`, `false`), `project` | Merge reliability. |
| Quality/reliability | `agent.error.count` | Counter | `role`, `entrypoint`, `stage`, `error.type` | Error taxonomy by role and stage. |
| Quality/reliability | `retry.count` | Counter | `role`, `stage`, `reason` | Retries, especially chunker retries. |
| Quality/reliability | `fallback.count` | Counter | `role`, `stage`, `reason` | LLM fallback paths such as deterministic file summaries. |
| Quality/reliability | `container.exec.count` | Counter | `role`, `image`, `exit_code_class` | Worker command reliability and container failures. |
| Memory/ingestion | `embedding.request.count` | Counter | `role`, `project`, `status` | Embedding volume and failure rate. |
| Memory/ingestion | `embedding.request.duration` | Histogram, seconds | `role`, `model`, `status` | Embedding latency/cost. |
| Memory/ingestion | `memory.retrieval.count` | Counter | `role`, `project`, `status` | Retrieval usage and misses. |
| Memory/ingestion | `memory.retrieval.duration` | Histogram, seconds | `role`, `project` | Retrieval latency. |
| Memory/ingestion | `repo_ingestion.files` | Counter | `project`, `outcome` (`processed`, `skipped`, `oversized`) | Ingestion throughput and skip reasons. |
| Memory/ingestion | `repo_ingestion.memories_created` | Counter | `project`, `memory_type` | Memory authoring yield. |
| Operations | `run.status` | Counter or derived from `runs` table | `role`, `pipeline`, `status`, `project` | Run-registry compatible success/failure totals. |
| Operations | `run.duration` | Histogram, seconds | `role`, `pipeline`, `status` | Run-level turnaround time. |
| Operations | `telemetry.export.failure` | Counter, if exporter instrumentation is added | `signal` (`logs`, `metrics`, `traces`) | Silent telemetry loss detection. |

All error-type values must come from a bounded enumeration (for example: `provider_error`, `timeout`, `rate_limit`, `context_limit`, `parse_error`, `tool_error`, `unknown_tool`, `budget_exceeded`, `database_error`, `validation_error`, `unknown`). Raw exception messages stay in logs, not metric labels.

### 3.6 Trace and span model

```mermaid
flowchart TD
  Root[agentic.trace] --> Invocation[agent.invocation span]
  Invocation --> Round[tool.round span]
  Invocation --> Stage[stage span]
  Round --> LLM[llm.request span]
  Round --> Tool[tool.call span]
  Stage --> Round
  LLM --> Metrics[OTel metrics]
  Invocation --> Summary[invocation complete log and metrics]
  Tool --> Detail[tool call log with invocation id and sequence]
```

Design details:

- Keep the existing root `agentic.trace` span and W3C `TRACEPARENT` propagation.
- Add an `agent.invocation` span with attributes `agent.role`, `agent.name`, `agent.invocation_id`, `project`, `pipeline`, `model`, `status`, and aggregate token/duration attributes.
- Add a `tool.round` span per model/tool round with `round.index`.
- Existing `llm.request` spans should gain `round.index`, `invocation_id`, and role attributes.
- Add `tool.call` spans with `tool.name`, `tool.status`, `tool.error_type`, `tool.duration_ms`, `tool.result_bytes`, `round.index`, and `call.index`.
- LangGraph node boundaries and concurrent `Send` fan-out in [`src/pipelines/task_groomer.py`](../src/pipelines/task_groomer.py:715) must preserve invocation context through explicit arguments or `contextvars`.
- Child processes launched by [`src/cli/orchestrator_runner.py`](../src/cli/orchestrator_runner.py:114) inherit `TRACEPARENT`; they should also inherit `AGENTIC_RUN_ID`/`AGENTIC_PARENT_RUN_ID` when a run exists.

---

## 4. Dashboard Blueprint

Provision dashboards under a dedicated Grafana folder `Agentic` using the existing file provider in [`docker/observability/config/grafana/provisioning/dashboards/dashboards.yaml`](../docker/observability/config/grafana/provisioning/dashboards/dashboards.yaml:1). Keep the existing log explorer dashboard and add the following dashboards.

### 4.1 `agentic-overview.json`

**Purpose:** single top-level health and performance view.

- Stat row: invocations in range, success rate, failed invocations, total tokens, estimated cost (optional), p95 invocation duration, tool calls, active projects.
- Time series: invocations by role; success/fail rate by role; invocation duration p50/p95 by role; tokens per invocation by role; token totals by role.
- Table: role, invocations, success %, avg tokens per invocation, p95 duration, avg LLM requests per invocation, avg tool calls per invocation.
- Variables: `project`, `role`, `model`, `pipeline`, `status`, interval.
- Drilldown links to token, tool, pipeline, and logs dashboards.

### 4.2 `agentic-llm-tokens.json`

**Purpose:** token economics, context growth, and provider health.

- Tokens by role/model/token type, stacked over time.
- Tokens per invocation distribution by role; average and p95.
- Tokens per individual LLM request distribution; prompt vs output ratio.
- Cache hit ratio by role/model; cached tokens over time.
- LLM request count, error count, error rate, and request latency p50/p95/p99 by role/model.
- Optional cost panel using a pricing rule or recording rule.
- Table: role, model, requests, input/output/cached tokens, avg request tokens, avg invocation tokens, cache hit %, error %.

### 4.3 `agentic-tool-calls.json`

**Purpose:** tool behavior, loop efficiency, and ordered tool-call inspection.

- Tool call frequency by role and tool; ranked top-N bar gauge/table.
- Tool error rate and unknown-tool count by role/tool.
- Tool latency p50/p95 by tool and role.
- Tool calls per LLM invocation ratio by role and tool.
- Histogram of tool calls per invocation and LLM requests per invocation.
- `ToolLoopBudgetExceeded` count by role.
- **Ordered tool-call sequence panel:** Loki logs table filtered by `invocation_id` (and optionally `trace_id`), ordered by `round_index` then `call_index`/`sequence`, with columns: timestamp, round, sequence, role, tool, status, duration_ms, result_bytes.
- **Ranked per-LLM-invocation tool panel:** aggregate `tool_call`/`llm_request` counts by `invocation_id`/LLM request sequence, sorted descending, to answer both interpretations of “ordered list by number of calls per LLM invocation”.
- Link from any row or trace id to the Tempo trace waterfall.

### 4.4 `agentic-pipeline-health.json`

**Purpose:** pipeline and orchestration throughput.

- Pipeline run count, success rate, and duration by pipeline.
- Stage count and duration by pipeline/stage; stage failure rate.
- Orchestrator iterations per run, pending tasks over time, stop-reason breakdown.
- Task transitions and review decisions: approve/reject rate, merge success/failure.
- Rework indicators: repeated worker/reviewer attempts and task re-queue/release counts.
- Variables: `project`, `pipeline`, `stage`.

### 4.5 `agentic-quality-errors.json`

**Purpose:** error taxonomy and fallback behavior.

- Error counts/rates by role, stage, and bounded `error_type`.
- LLM request errors by provider/model/error type.
- JSON/structured-output parse failures by role/stage.
- Retry counts, chunker retry attempts, deterministic fallback counts.
- Container execution failures and exit-code classes.
- Embedding and memory-retrieval errors.
- Recent error log stream with trace links.

### 4.6 `lgtm-stack-health.json`

**Purpose:** observability stack self-monitoring.

- Alloy, Loki, Tempo, and Mimir scrape health and resource usage.
- Metric ingestion, active series, and query latency where exporter metrics exist.
- Dashboard/reload status and storage/retention indicators.
- Low-cardinality warning panel for series growth.

### 4.7 Existing dashboard updates

- Update [`local-logs-overview.json`](../docker/observability/config/grafana/dashboards/local-logs-overview.json:1) to add a `role` filter if `role` becomes a Loki label, a `trace_id`/`invocation_id` filter, and links to the new dashboards.
- Keep it as the raw stream/explore view; do not overload it with aggregate metric panels.

### 4.8 Query patterns to validate

> Actual Mimir metric names must be confirmed after OTLP translation before writing dashboard JSON.

```promql
# Role invocation counts
sum by (role) (increase(agent_invocation_count[5m]))

# Role success rate
sum by (role) (rate(agent_invocation_count{status="ok"}[$__rate_interval]))
/
sum by (role) (rate(agent_invocation_count[$__rate_interval]))

# Average tokens per invocation by role
sum by (role) (rate(agent_invocation_tokens_sum[$__rate_interval]))
/
sum by (role) (rate(agent_invocation_count[$__rate_interval]))

# p95 execution duration by role
histogram_quantile(0.95,
  sum by (le, role) (rate(agent_invocation_duration_bucket[$__rate_interval]))
)

# Tool calls per role ranked
sort_desc(sum by (role, tool_name) (increase(tool_call_count[$__rate_interval])))

# Tool calls per LLM request by role
sum by (role) (rate(tool_call_count[$__rate_interval]))
/
sum by (role) (rate(llm_request_count[$__rate_interval]))
```

```logql
# Ordered tool calls for one invocation
{app="agentic"}
  | json
  | event="tool_call"
  | invocation_id="$invocation_id"
  | line_format "round={{.round_index}} seq={{.call_index}} tool={{.tool}} status={{.status}} ms={{.duration_ms}}"
```

---

## 5. Waterfall Implementation Plan

Work proceeds in dependency order. Each phase must pass its gate before the next phase begins. Work is separated by codebase area so different contributors or modes can execute one area at a time.

### Phase 0 — Contract, Naming, and Baseline Audit

**Area:** documentation, existing runtime behavior, and query validation

| Step | Files / Area | Work | Exit criteria |
| :--- | :--- | :--- | :--- |
| 0.1 | [`docs/SPEC.md`](../docs/SPEC.md:409), new ADR in [`docs/decisions/`](../docs/decisions/) | Define the telemetry contract: invocation definition, role taxonomy, error taxonomy, required fields, low-cardinality rules, span model, and metric names. | Spec/ADR reviewed and approved. |
| 0.2 | [`docker/observability/`](../docker/observability/README.md:1), running LGTM stack | Baseline audit: run one `exec_agent` call, one pipeline, and one orchestrator run; inspect Loki labels/body, Mimir metric names, Tempo traces, and Grafana links. Record actual OTLP→Mimir metric names and any missing/empty fields. | Baseline notes captured; exact Prometheus metric names and label values confirmed for dashboard authoring. |
| 0.3 | [`src/logger/`](../src/logger/) docs and role contracts in [`src/roles/`](../src/roles/) | Confirm role-to-agent mapping and invocation boundaries with owners. Identify e.g. whether `task_groomer` stages and `file_summary` per-file calls use individual invocations or aggregate invocations. | Role mapping table approved; any exceptions documented. |
| 0.4 | [`docs/todo.md`](../docs/todo.md:107) | Reconcile this plan with existing telemetry cleanup items: test telemetry isolation, `env` tagging, and default sink behavior. | No conflicting telemetry direction remains. |

**Gate 0:** approved contract + verified metric names + role taxonomy.

### Phase 1 — Telemetry Foundation

**Area:** `src/logger/`

| Step | Files | Work | Exit criteria |
| :--- | :--- | :--- | :--- |
| 1.1 | [`src/logger/metrics.py`](../src/logger/metrics.py:77) | Extend `MetricsRecorder` with invocation, LLM, tool, pipeline, stage, error, retry, and optional operation instruments. Add `role`, `entrypoint`, `status`, `error.type` attributes. Add OTel `Resource` with `service.name`/`service.namespace`. Make export interval configurable. Add safe flush/shutdown support. Preserve existing `llm.tokens`, `llm.request.duration`, and `llm.request.count` compatibility. | Unit tests prove correct instrument records, low-cardinality attributes, resource identity, and export lifecycle. |
| 1.2 | New module under [`src/logger/`](../src/logger/) | Add a single-source-of-truth invocation/instrumentation helper: `invocation_id` generation, role normalization, `run_id` lookup from `runtime.run_context`, timing, token/tool counters, status/error classification, and a context manager for invocation spans/records. Keep dependency injection explicit; no global telemetry singleton. | Helper is used by `TelemetryLogger`; role normalization and context behavior covered by tests. |
| 1.3 | [`src/logger/telemetry.py`](../src/logger/telemetry.py:295) | Extend `TelemetryLogger` to publish role, invocation, run, and stage fields; add invocation start/complete, tool-call, stage, and error record helpers; add invocation span attributes; ensure `record_llm_request` logs full tokens/duration/prompt summary and emits only low-cardinality metric attributes. | Existing tests pass; new tests prove invocation and tool events include all contract fields and trace correlation. |
| 1.4 | [`src/logger/sinks.py`](../src/logger/sinks.py:24) | Add bounded `role` to Loki labels while keeping `invocation_id` and sequence fields in the JSON body. Document label versus body fields and avoid high-cardinality labels. | Sink tests prove labels are bounded and invocation/tool details remain parseable in Loki. |
| 1.5 | [`src/logger/loki.py`](../src/logger/loki.py:32), [`src/logger/__init__.py`](../src/logger/__init__.py:1) | Wire the new metrics/invocation helper into `build_loki_telemetry`; expose minimal new API and a shared shutdown helper if needed. Avoid widening the public surface unnecessarily. | Imports and fake-telemetry tests pass; no duplicate wrappers or global singleton. |
| 1.6 | [`tests/test_telemetry.py`](../tests/test_telemetry.py:1), new `tests/test_metrics.py`, [`tests/conftest.py`](../tests/conftest.py:57) | Lock down key business requirements with focused tests: invocation aggregation, role attribution, tool ordering fields, token sums, status/error metrics, and telemetry isolation. Update shared test doubles for new fields. | `pdm run pytest` passes; tests do not touch real Loki/OTLP. |

**Gate 1:** logger foundation tests pass; a fake telemetry run emits invocation, LLM, tool, and error records with valid attributes; shutdown flush is verified.

### Phase 2 — Execution Primitives

**Area:** `src/tool_loop.py`, `src/role_loop.py`, `src/model_factory.py`, `src/runtime/`

| Step | Files | Work | Exit criteria |
| :--- | :--- | :--- | :--- |
| 2.1 | [`src/tool_loop.py`](../src/tool_loop.py:42) | Instrument `execute_tool_calls` and `run_tool_loop` with timing, round index, call index, tool name, status, bounded error type, result bytes, and budget-exceeded detection. Add an optional observer/protocol so existing `on_tool_call` callbacks remain compatible. Emit `tool.call` spans and optional metrics/log hooks. | Tool-loop tests verify ordered call indices, durations, error classification, and `ToolLoopBudgetExceeded` signaling. |
| 2.2 | [`src/role_loop.py`](../src/role_loop.py:22) | Wrap the full role loop in one invocation context; pass `role` through to model wrapping and tool instrumentation; emit invocation complete with duration, token totals, LLM request count, tool call count, and status. Ensure non-tool roles still record single-shot invocations. | Both tool-using and single-shot roles produce one invocation record and one span. |
| 2.3 | [`src/model_factory.py`](../src/model_factory.py:283) | Propagate `role` and invocation context through `ModelBacked` and wrapped models; keep wrapping idempotent; ensure secondary models (`task_manager`, `memory_manager`) are attributed to their own roles. | Fake models confirm role attribution and no duplicate LLM request records. |
| 2.4 | [`src/runtime/run_context.py`](../src/runtime/run_context.py:1) and instrumentation helper | Make `run_id` available to telemetry without importing storage; ensure context propagates across LangGraph nodes, threads, and child processes. Preserve existing `TRACEPARENT` behavior. | Tests for context propagation and child-process environment construction pass. |

**Gate 2:** a fake tool-calling role produces one invocation span with ordered `llm.request` and `tool.call` spans, accurate token/call totals, and correct terminal status.

### Phase 3 — Application and Business Logic Call Sites

**Area:** entrypoints, pipelines, agents, repository ingestion, runtime/storage

#### 3A — Entrypoints and shared pipeline plumbing

| Step | Files | Work | Exit criteria |
| :--- | :--- | :--- | :--- |
| 3A.1 | [`src/exec_agent.py`](../src/exec_agent.py:80) | Wrap `run_role` in an invocation; record role, duration, model, token totals, status, and error path; emit success/failure and tool logs with invocation id; flush telemetry on exit. | A sample `exec_agent` call produces one complete invocation record, metric set, and flushed trace. |
| 3A.2 | [`src/pipelines/base.py`](../src/pipelines/base.py:272) | Add pipeline/stage instrumentation around `run_pipeline_cli`: pipeline duration/status/count metrics; pass role metadata to runners; ensure cleanup/shutdown in `finally`. | Pipeline CLI tests verify lifecycle records and metrics for success and exception paths. |
| 3A.3 | [`src/main.py`](../src/main.py:1), [`src/cli/orchestrator_runner.py`](../src/cli/orchestrator_runner.py:114) | Instrument CLI turns/commands and child-process launch; propagate run and trace context; record CLI errors; flush telemetry. | Interactive CLI and child runner preserve trace/run context and record errors. |

#### 3B — Layer-1 pipelines

| Step | Files | Work | Exit criteria |
| :--- | :--- | :--- | :--- |
| 3B.1 | [`src/pipelines/worker_agent.py`](../src/pipelines/worker_agent.py:125) | Map `worker_agent` to role `worker`; wrap execute stage in an invocation; propagate tool instrumentation; record task id only in logs/spans; emit success/fail. | Worker run emits worker-role invocation, tool calls, token totals, and status. |
| 3B.2 | [`src/pipelines/review_agent.py`](../src/pipelines/review_agent.py:169) | Map to role `reviewer`; instrument review invocation; count approve/reject decisions; classify parse and tool errors; record feedback length/summary only as log fields. | Review success and rejection paths produce decision metrics and role success/fail rate. |
| 3B.3 | [`src/pipelines/merge_agent.py`](../src/pipelines/merge_agent.py:168) | Map to role `merge`; instrument merge invocation; record merged true/false and git merge failure classification. | Approved and failed merge paths produce correct invocation/merge status. |
| 3B.4 | [`src/pipelines/task_groomer.py`](../src/pipelines/task_groomer.py:560) | Map stages to `task_expounder`, `task_chunker`, `task_groomer`, and `memory_manager` roles; instrument stage invocations; record chunk retry counts/parse errors; ensure concurrent `Send` fan-out preserves invocation context; emit stage and task-commit metrics. | Groomer run emits per-stage role invocations, retry metrics, and concurrent per-chunk records with distinct invocation ids. |
| 3B.5 | [`src/pipelines/repo_ingestion.py`](../src/pipelines/repo_ingestion.py:327), [`src/repository_ingestion/file_memory_agent.py`](../src/repository_ingestion/file_memory_agent.py:55) | Map summarization to role `file_summary`; instrument per-file/folder LLM calls and deterministic fallback paths; count processed/skipped/oversized files; instrument embeddings and retrieval; add aggregate ingestion summary instead of relying only on per-file metrics. | Limited ingestion run produces file-count, memory-count, fallback, token, and duration metrics without unbounded labels. |

#### 3C — Main agents

| Step | Files | Work | Exit criteria |
| :--- | :--- | :--- | :--- |
| 3C.1 | [`src/orchestrator_agent.py`](../src/orchestrator_agent.py:266) | Instrument `fetch_tasks` as role `task_manager` and `orchestrate` as role `orchestrator`; wrap each `_invoke` in invocation context; record iterations, pending counts, stop reason, budget exceeded, and tool calls. | Orchestrator run emits per-iteration role invocations, pending/stop metrics, and tool sequences. |
| 3C.2 | [`src/master_agent.py`](../src/master_agent.py:139) | Wrap each `send` turn as role `master`; instrument `_tool_node` tool calls; record turn duration/tokens/status and conversation/thread id in logs only. | Master turn produces a master invocation with tool spans and trace correlation. |

#### 3D — Runtime and registry integration

| Step | Files | Work | Exit criteria |
| :--- | :--- | :--- | :--- |
| 3D.1 | [`src/runtime/run_recorder.py`](../src/runtime/run_recorder.py:37), [`src/storage/run_store.py`](../src/storage/run_store.py:208) | Decide integration between run registry and observability: carry `run_id` into telemetry; optionally emit run status/duration/token metrics at run close; ensure registry events and dashboards agree on terminology. | Run records and telemetry can be correlated by `run_id`; optional run metrics match registry statuses. |
| 3D.2 | [`src/tools/`](../src/tools/) (tool wrappers) | Confirm existing tool error strings and exceptions are converted into bounded tool status/error classifications without changing tool behavior; add explicit status only where needed (git/docker/bash external failures). | Tool error taxonomy is consistent across tool types; no raw exception text enters metric labels. |

**Gate 3:** every entrypoint listed in the SPEC emits a complete invocation with role, duration, token totals, tool sequence, and status; failed and budget-exhausted paths emit failure metrics and logs.

### Phase 4 — LGTM Stack Configuration

**Area:** `docker/observability/config/` and `docker-compose.yml`

| Step | Files | Work | Exit criteria |
| :--- | :--- | :--- | :--- |
| 4.1 | [`docker/observability/config/alloy.alloy`](../docker/observability/config/alloy.alloy:178) | Verify OTLP receiver/exporter paths after new metrics. Add resource enrichment (`service.name`, `service.namespace`, `deployment.environment`) for OTLP signals. Confirm batch processor and Loki/Tempo/Mimir endpoints. If application logs remain direct-pushed, add no-op documentation; if migrated to OTLP, add structured log normalization for `event`, `role`, `tool`, and structured metadata. Keep existing file/docker log discovery working. | Alloy starts cleanly; synthetic OTLP logs, metrics, and traces appear in Loki/Tempo/Mimir; existing container logs still flow. |
| 4.2 | [`docker/observability/config/tempo.yaml`](../docker/observability/config/tempo.yaml:29) | Extend Tempo span metrics processor dimensions for role/agent/tool/stage/status attributes; verify service graph and exemplar flow to Mimir. Ensure trace-to-metrics and trace-to-logs links still work. | Tempo span metrics with new dimensions are queryable in Mimir; exemplars link back to traces and logs. |
| 4.3 | [`docker/observability/config/mimir.yaml`](../docker/observability/config/mimir.yaml:1), optional new rules file | Add recording rules for per-role aggregates, success ratios, token-per-invocation rates, tool-call ratios, and optional cost calculations. Confirm series cardinality and 7-day retention behavior. | Recording rules evaluate without error; dashboard queries can use stable aggregate names. |
| 4.4 | [`docker/observability/config/grafana/provisioning/datasources/datasources.yaml`](../docker/observability/config/grafana/provisioning/datasources/datasources.yaml:1) | Validate Loki/Tempo/Mimir datasource UIDs, `tracesToMetrics`, `tracesToLogsV2`, exemplar destinations, and default intervals. Add any missing link configuration for new dashboards. | Grafana Explore links logs to traces and traces to metrics successfully. |
| 4.5 | [`docker/observability/config/grafana/provisioning/dashboards/dashboards.yaml`](../docker/observability/config/grafana/provisioning/dashboards/dashboards.yaml:1), [`docker-compose.yml`](../docker-compose.yml:79) | Organize dashboards into a dedicated folder if desired; mount any Mimir rules/config files; update Grafana default home dashboard if the new overview should replace the raw log view. | Grafana provisions the new folder/dashboards automatically and reloads on updates. |
| 4.6 | [`docker/observability/README.md`](../docker/observability/README.md:1) | Document telemetry flow, dashboard catalog, query locations, validation commands, retention, and troubleshooting for Alloy/Tempo/Mimir/Loki. | README matches the actual stack and config. |

**Gate 4:** a live local stack receives and stores logs, metrics, and traces from the application; Tempo span metrics and Mimir recording rules work; datasource links work.

### Phase 5 — Grafana Dashboards

**Area:** `docker/observability/config/grafana/dashboards/`

| Step | Files | Work | Exit criteria |
| :--- | :--- | :--- | :--- |
| 5.1 | New dashboard JSON: `agentic-overview.json` | Build the top-level role/invocation/health dashboard using the verified Mimir names and Loki/Tempo links. | Dashboard loads with no datasource errors; all panels show live data or explicit no-data states. |
| 5.2 | New dashboard JSON: `agentic-llm-tokens.json` | Build token, cost, cache, and LLM latency panels. | Role/model token drilldowns and per-invocation distributions work. |
| 5.3 | New dashboard JSON: `agentic-tool-calls.json` | Build tool frequency, latency, failure, loop, and ordered invocation tool-call panels. Include both ranked counts and ordered sequence views. | Selecting an invocation shows ordered tool calls; per-role frequency is ranked correctly. |
| 5.4 | New dashboard JSON: `agentic-pipeline-health.json` | Build pipeline/stage/orchestrator/task/review/merge dashboards. | Pipeline and orchestrator metrics render correctly, including stop reasons and review/merge outcomes. |
| 5.5 | New dashboard JSON: `agentic-quality-errors.json` | Build error taxonomy, retry, fallback, embedding, and container failure panels. | Error panels use bounded error types and link to relevant logs/traces. |
| 5.6 | New dashboard JSON: `lgtm-stack-health.json` | Build stack self-monitoring dashboard from Alloy/Loki/Tempo/Mimir scrape metrics. | Stack health panels populate from existing self-scrape data. |
| 5.7 | [`local-logs-overview.json`](../docker/observability/config/grafana/dashboards/local-logs-overview.json:1) | Add role/invocation/trace filters and cross-links; remove misleading panel defaults if any. | Log explorer remains functional and links to new dashboards. |
| 5.8 | Dashboard validation | Validate JSON with available tooling, confirm provisioning reload, exercise time ranges and variables, check trace/log links, and ensure no high-cardinality query causes Grafana/Mimir timeouts. | Provisioning log is error-free; dashboard QA checklist passes. |

**Gate 5:** all dashboards render from live data; every requested metric is visualized; trace/log/metric drilldowns work end-to-end.

### Phase 6 — Validation, Tests, Documentation, and Rollout

**Area:** repository-wide verification and documentation

| Step | Files / Area | Work | Exit criteria |
| :--- | :--- | :--- | :--- |
| 6.1 | `tests/` and inline checks | Add focused unit tests for key business requirements: invocation token totals equal summed request tokens, role mapping, success/fail status, ordered tool calls, budget-exceeded status, and reload-safe metric instrumentation. Use inline scripts for exploratory verification rather than ephemeral tests. | `pdm run pytest` passes; tests do not require live LGTM. |
| 6.2 | Local stack via `docker compose` | Run end-to-end scenarios: `exec_agent`, `worker_agent`, `review_agent`, `merge_agent`, `task_groomer`, limited `repo_ingestion`, `orchestrator_agent`, and one `master_agent` turn. Include a forced error and a budget-exceeded scenario. | Every scenario appears in Loki, Mimir, and Tempo with the expected role, invocation, tools, tokens, duration, and status. |
| 6.3 | [`docs/SPEC.md`](../docs/SPEC.md:409), [`docs/decisions/`](../docs/decisions/), [`docker/observability/README.md`](../docker/observability/README.md:1) | Finalize documentation: telemetry contract, metric catalogue, dashboard catalog, query examples, and operational validation commands. | Documentation matches implemented metrics and dashboard names. |
| 6.4 | Telemetry hygiene | Address test telemetry pollution and environment tagging noted in [`docs/todo.md`](../docs/todo.md:159); ensure dashboards can filter `env="test"` or production-only streams. Verify cardinality/retention and decide whether old polluted data should be cleaned or ignored. | Local dashboards separate test and production signals; no unbounded label added. |
| 6.5 | Optional operational hardening | Add Mimir alert rules for role failure rates, LLM error spikes, token budget thresholds, orchestrator no-progress, or stack health; add Grafana unified alerting if desired. | Optional alerting design approved and tested separately. |

**Gate 6:** acceptance checklist complete; dashboards are documented, reliable, and backed by tested telemetry.

---

## 6. Dependency Waterfall

```mermaid
flowchart LR
  P0[Phase 0 Contract and Baseline] --> P1[Phase 1 Logger Foundation]
  P1 --> P2[Phase 2 Execution Primitives]
  P2 --> P3[Phase 3 Application Call Sites]
  P0 --> P4[Phase 4 LGTM Stack Config]
  P3 --> P4
  P4 --> P5[Phase 5 Grafana Dashboards]
  P5 --> P6[Phase 6 Validation and Rollout]
  P1 --> P6
```

Phase 4 can begin config-only work after Phase 0, but dashboard authoring should wait for Phase 3 output and the Phase 4 metric-name verification.

---

## 7. Risks and Open Decisions

| Risk / decision | Proposed handling | Needs decision |
| :--- | :--- | :--- |
| Short-lived CLI processes drop metrics/spans | Add shared telemetry flush/shutdown and call it from every CLI entrypoint; make export interval configurable for local runs. | Confirm flush-on-exit is acceptable latency-wise. |
| OTel metric names change after Mimir OTLP ingestion | Gate 0 records actual names; dashboards use verified Prometheus names; retain a naming table in docs. | No, unless you want to rename existing `llm.*` metrics. |
| `role` as Loki label vs structured metadata | Proposed: bounded `role` label for easy aggregation; keep `invocation_id` in body/structured metadata only. | Confirm whether strict Loki label cardinality policy requires structured metadata. |
| Direct Loki push bypasses Alloy normalization | Keep direct push initially; normalize in Loki queries or move `LokiSink` to OTLP in a later phase. | Decide if Phase 4 should include migrating logs to OTLP. |
| `file_summary` per-file invocation volume | Emit per-file summaries as invocations with aggregate ingestion-stage metrics; do not put file path in any label. | Confirm desired per-file dashboard granularity. |
| Orchestrator/task-groomer concurrency | Use explicit context propagation/contextvars and test concurrent `Send` fan-out. | None. |
| Cost metrics lack pricing source | Add a bounded pricing map in recording rules or a config object; otherwise show token cost proxy only. | Decide whether cost panels are in scope now. |
| Existing local test telemetry pollution | Add environment/test filter labels and isolation; clean data only if desired. | Confirm whether old local data should be wiped with `docker compose down -v`. |
| Roles with zero token usage | `llm.tokens` skips zero values; ensure invocation count and request count still record so dashboards show volume. | None. |

---

## 8. Acceptance Checklist

- [ ] Every role invocation emits exactly one invocation record with `role`, `invocation_id`, `run_id` when present, duration, status, token totals, LLM request count, and tool call count.
- [ ] Mimir exposes role-based invocation counts, duration histograms, tokens-per-invocation histograms, tool call counters, and role success/fail ratios.
- [ ] Grafana overview answers all six requested questions without ad-hoc queries.
- [ ] Selecting an invocation shows ordered tool calls with round, sequence, tool, status, duration, and result size.
- [ ] Tempo traces show invocation → tool round → LLM/tool spans with working log and metric links.
- [ ] Loki records remain low-cardinality in labels while retaining parseable invocation/tool detail in the body.
- [ ] Failure paths (provider error, parse error, unknown tool, tool error, budget exceeded) produce correct status and bounded error metrics.
- [ ] Short CLI runs flush metrics and spans before exit.
- [ ] Documentation, dashboard README, and automated tests match the implemented contract.
