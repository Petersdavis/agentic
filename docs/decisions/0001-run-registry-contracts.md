# 0001 — Run registry contracts and event payload schema

- **Status:** accepted
- **Date:** 2026-12-19
- **Scope:** agentic repository (run registry schema, `RunStore`, run context,
  launcher lifecycle, streamed CLI output, read-only run board)
- **Amended:** 2026-12-20 — see [Amendments](#amendments) for the shipped
  `run_events` key design, which supersedes the `id` + `UNIQUE` + index shape
  below.
- **Related:** `docs/decisions/0003-project-context-env.md`,
  `docs/decisions/0004-project-conversation-registry.md`, `docs/SPEC.md`,
  `src/runtime/run_context.py`, `src/storage/run_store.py`,
  `src/storage/migrations.py`, `src/storage/schema.py`, `src/tools/cli_tools.py`,
  `src/logger/tracer.py`, `src/tools/docker_tools.py`

## Amendments

### 2026-12-20 — `run_events` key design superseded by the shipped migration

Task-003 shipped migration v5 (`MIGRATION_005_RUNS_AND_RUN_EVENTS_SQL`,
`src/storage/schema.py`) with requirement 5 of that task treated as
authoritative over the `run_events` shape in
[`run_events` table and `seq` allocation](#run_events-table-and-seq-allocation)
below. The shipped table is:

| Column | Type | Null | Notes |
|---|---|---|---|
| `run_id` | `TEXT` | `NOT NULL` | `REFERENCES runs(run_id) ON DELETE CASCADE` |
| `seq` | `INTEGER` | `NOT NULL` | per-run monotonic sequence, starts at 1 |
| `ts` | `TEXT` | `NOT NULL` | UTC ISO-8601, millisecond precision |
| `kind` | `TEXT` | `NOT NULL` | one of `EVENT_KINDS`; no `CHECK` constraint |
| `payload_json` | `TEXT` | `NOT NULL` | compact JSON object; `<= 32768` UTF-8 bytes |

with `PRIMARY KEY (run_id, seq)`.

Consequences, which supersede the corresponding lines below:

- There is **no `id` column** on `run_events`. The `INTEGER PRIMARY KEY
  AUTOINCREMENT` insert-order column described in the table above was not
  created.
- There is **no separate `UNIQUE(run_id, seq)` constraint** and **no separate
  index on `run_events(run_id, seq)`**. The composite `PRIMARY KEY (run_id, seq)`
  supplies per-run uniqueness *and* the ordered-lookup index that the
  "an index on `run_events(run_id, seq)` is part of the contract" bullet below
  required. Ordering reads (`WHERE run_id = ? ORDER BY seq`) remain a range scan.
- `seq` allocation is unchanged from this document: `COALESCE(MAX(seq), 0) + 1`
  computed inside the same write transaction as the insert.
- `ON DELETE CASCADE` on `run_events.run_id` is unchanged.

Downstream tasks (`RunStore` in task-004, the recorder in task-006, the CLI
streaming in task-008, the board in task-009/task-010) must not assume an `id`
column exists on `run_events`, and must not assume a `created_at` column:
`run_events` has `ts` only.

### 2026-12-20 — `runs` gained columns beyond this document

Task-003 requirement 3 added six columns to `runs` that the
[`runs` table](#runs-table) section below does not list:

| Column | Type | Null | Notes |
|---|---|---|---|
| `project` | `TEXT` | `NULL` | project id; named `project`, not `project_id`; unconstrained |
| `conversation_id` | `TEXT` | `NULL` | conversation the run belongs to; unconstrained |
| `workspace` | `TEXT` | `NULL` | worktree path the run executed in; unconstrained |
| `branch` | `TEXT` | `NULL` | git branch the run executed on; unconstrained |
| `model` | `TEXT` | `NULL` | model name, when the run made LLM calls; unconstrained |
| `metadata` | `TEXT` | `NULL` | free-form JSON text; unconstrained |

None of these six carries a `CHECK` constraint or a default. The `runs` table as
shipped therefore has 21 `STRICT` columns, not the 15 listed below. Everything
this document says about the 15 listed columns (types, nullability, the single
`CHECK` on `status`, no `CHECK` on `role`/`pipeline`, no FK on `parent_run_id`,
no SQLite timestamp defaults) is unchanged.

`runs.host` *is* present as specified below, so pid + host staleness detection
(ADR 0002) can rely on it.

### 2026-12-20 — a third amendment follows from the two above

`runs` has no `updated_at` and no heartbeat column, and `run_events` has no
`created_at`. `runs.started_at` therefore remains the only timestamp basis for
staleness, exactly as ADR 0002 requires — that ADR's rule needs no change.

## Context

Nothing in the repository records that a run happened. Today:

- There is no run identifier at all. A child process spawned by
  `src/tools/cli_tools.py` (`run_pipeline`, `run_agent`) or
  `src/cli/orchestrator_runner.py` is correlated to its parent only by the W3C
  `TRACEPARENT` header (`src/logger/tracer.py`, `TRACEPARENT_ENV = "TRACEPARENT"`,
  forwarded by `_FORWARDED_ENV_KEYS` in `src/tools/docker_tools.py` and
  propagated by `src/cli/orchestrator_runner.py`). A traceparent identifies a
  *span*, not a durable row: it is not queryable, not ordered, and carries no
  prompt, status, or token count.
- There is no `runs` or `run_events` table. `src/storage/schema.py` has three
  built-in migrations (`001_core_memory_schema`,
  `002_unified_plan_task_schema`, `003_project_registry_schema` in
  `src/storage/migrations.py`) and its `EXPECTED_TABLES` tuple lists eleven
  tables, none of which is `runs` or `run_events`.
- `src/runtime/` does not exist yet, and `src/storage/run_store.py` does not
  exist yet.
- `src/tools/cli_tools.py::_run_command(command, stdin_text, cwd, timeout)` uses
  `subprocess.run(..., capture_output=True, text=True)`, so a long command's
  stdout and stderr are only visible after it exits, and the two streams are
  merged into one returned string (`"stdout:"` / `"stderr:"` blocks). Its
  `_truncate_output(text, limit)` keeps head **and** tail with a symmetric
  `... [N character(s) omitted] ...` marker, which is a different convention
  from the head-only convention this document defines.

Downstream work (a migration, a store, a run context, a launcher, streamed CLI
output, and a read-only board) all have to agree on the same names, shapes and
caps *before* any of them is written. This document is that agreement. It is a
contract only: it fixes names, accepted values, column sets, payload keys and
numeric caps so that the implementation tasks can be written and reviewed
independently against it.

## Decision

**The run registry is a `runs` header table plus an append-only `run_events`
table in the existing SQLite database, keyed by `run_<32 lowercase hex chars>`
run ids that are minted only by the launching process and propagated to children
as `AGENTIC_RUN_ID` / `AGENTIC_PARENT_RUN_ID`, with a fixed per-kind event
payload schema, a single head-truncation primitive, and a 32768-byte
`payload_json` cap.**

### Run id format and generator

- Format: `run_<32 lowercase hex chars>` — the literal prefix `run_`, then
  `uuid.uuid4().hex` (32 lowercase hexadecimal characters, no dashes).
- Accepted-value regex: `^run_[0-9a-f]{32}$`, exposed as `RUN_ID_PATTERN` in
  `src/runtime/run_context.py` with the declared signature
  `RUN_ID_PATTERN: re.Pattern[str] = re.compile(r"^run_[0-9a-f]{32}$")`.
  Every run id read from an environment variable or a CLI argument is validated
  against `RUN_ID_PATTERN` before use.
- Generator: `new_run_id() -> str` in `src/runtime/run_context.py`, returning a
  fresh id matching `RUN_ID_PATTERN`.
- Ids are never reused, never derived from timestamps, and never derived from
  the task id, role, or attempt. Two attempts of the same task get two
  unrelated ids.
- **Ownership:** only the process that launches a run (the launcher) calls
  `new_run_id()`. A child process must read its run id from the environment
  (`ENV_RUN_ID`); minting a new id inside a child would silently orphan an
  inner run from its launcher's row.

### Environment variables

Defined in `src/runtime/run_context.py`:

| Constant | Value | Meaning |
|---|---|---|
| `ENV_RUN_ID` | `"AGENTIC_RUN_ID"` | the run id of the child itself |
| `ENV_PARENT_RUN_ID` | `"AGENTIC_PARENT_RUN_ID"` | the run id of the launching run |

- Both are injected into the child environment **alongside the existing
  `TRACEPARENT`** variable, as an explicit `env=` snapshot; `os.environ` in the
  parent is not mutated by a tool call.
- Children spawned through Docker inherit them by the same mechanism
  `_FORWARDED_ENV_KEYS` in `src/tools/docker_tools.py` already uses for
  `TRACEPARENT`.
- A child with **neither** variable set is treated as having **no run context**:
  it runs, but emits no run rows and no run events, and it does not mint an id.
- `AGENTIC_RUN_ID` is the presence check: `AGENTIC_RUN_ID` set (and matching
  `RUN_ID_PATTERN`) means the process has run context; unset or invalid means it
  has none. `AGENTIC_PARENT_RUN_ID` alone does not create run context.

### Role and pipeline columns

Two columns, not one. Role and pipeline are different axes: a role is *what kind
of agent/pipeline entrypoint ran*, a pipeline is *which named pipeline, if any,
it belongs to*.

| Column | Type | Null | Accepted values |
|---|---|---|---|
| `runs.role` | `TEXT` | `NOT NULL` | one of `ROLE_VALUES` |
| `runs.pipeline` | `TEXT` | `NULL` | lowercase `snake_case` pipeline name, or `NULL` |

- `ROLE_VALUES = ("orchestrator", "task_expounder", "task_chunker", "task_groomer", "worker", "memory_manager", "other")`.
- Canonical known pipeline values: `"task_groomer"`, `"orchestrator"`.
  `NULL` means "not part of a named pipeline". Any other lowercase `snake_case`
  name is legal for a future pipeline.
- An unknown role value supplied by a writer is **coerced to `"other"`** — the
  writer never raises and never stores an off-list value.
- **Neither column gets a `CHECK` constraint.** Adding a role or a pipeline name
  must never require a migration; the closed set is enforced in Python by the
  writers, not by SQLite.
- Aggregation: per-role counts group by `role` only (never by
  `pipeline || role`), so `"other"` is a real, stable bucket.
- Display: the run board renders `pipeline/role` when `pipeline` is set
  (e.g. `task_groomer/task_groomer`) and `role` alone when `pipeline` is `NULL`.

### Run status values

`runs.status` is `TEXT NOT NULL` and **is** constrained by a `CHECK` on the
column, because the set is closed by this decision and every reader branches on
it:

| Value | Meaning |
|---|---|
| `"running"` | the row exists and the run has not closed |
| `"succeeded"` | the child exited with status 0 |
| `"failed"` | the child exited non-zero, or a hard error prevented completion |
| `"cancelled"` | the child was killed (timeout, signal, user abort) |

### `runs` table

> **Extended — see [Amendments](#amendments).** The shipped migration v5 adds
> `project`, `conversation_id`, `workspace`, `branch`, `model`, and `metadata`
> to the columns below.

Header row, one per run. Exact columns:

| Column | Type | Null | Notes |
|---|---|---|---|
| `run_id` | `TEXT` | `PRIMARY KEY` | `run_<32 hex>` per `RUN_ID_PATTERN` |
| `parent_run_id` | `TEXT` | `NULL` | the launching run's id; **no foreign key**, deliberately (see retention) |
| `role` | `TEXT` | `NOT NULL` | one of `ROLE_VALUES`; off-list values coerced to `"other"` |
| `pipeline` | `TEXT` | `NULL` | lowercase `snake_case`; `NULL` = not part of a named pipeline |
| `task_id` | `TEXT` | `NULL` | plan task id, e.g. `task-004` |
| `attempt` | `INTEGER` | `NULL` | 1-based attempt number for that task |
| `status` | `TEXT` | `NOT NULL` | `CHECK (status IN ('running','succeeded','failed','cancelled'))` |
| `started_at` | `TEXT` | `NOT NULL` | UTC ISO-8601, millisecond precision |
| `ended_at` | `TEXT` | `NULL` | UTC ISO-8601, millisecond precision; `NULL` while running |
| `pid` | `INTEGER` | `NULL` | child process id, when the launcher knows it |
| `host` | `TEXT` | `NULL` | hostname the run executed on |
| `prompt` | `TEXT` | `NULL` | canonical top-level prompt, head-capped at 20000 chars |
| `output` | `TEXT` | `NULL` | canonical final output, head-capped at 20000 chars |
| `tokens` | `INTEGER` | `NULL` | single integer total, input + output, across the run |
| `error` | `TEXT` | `NULL` | last error message, `<= 2000` chars |

- **Timestamps:** UTC ISO-8601 with millisecond precision,
  `YYYY-MM-DDTHH:MM:SS.mmmZ` (e.g. `2026-12-19T14:03:22.417Z`). They are
  generated in **Python**, never by a SQLite default — reusing the existing
  `utc_now_iso()` convention in `src/storage/migrations.py`, which formats
  `strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"`. Both `runs.*_at` and
  `run_events.ts` use this same format so that string comparison equals time
  ordering.
- `parent_run_id` intentionally has **no foreign key** to `runs(run_id)`: a
  future retention job must be able to prune a parent row without blocking on,
  or cascading into, its children.

### `run_events` table and `seq` allocation

> **Superseded in part — see [Amendments](#amendments).** The shipped
> migration v5 uses `PRIMARY KEY (run_id, seq)` with no `id` column, no
> separate `UNIQUE`, and no separate index. The table below is the original
> design and is retained for the reasoning; do not implement it verbatim.

Append-only. Exact columns:

| Column | Type | Null | Notes |
|---|---|---|---|
| `id` | `INTEGER` | `PRIMARY KEY AUTOINCREMENT` | insert order across all runs |
| `run_id` | `TEXT` | `NOT NULL` | `REFERENCES runs(run_id) ON DELETE CASCADE` |
| `seq` | `INTEGER` | `NOT NULL` | per-run monotonic sequence, starts at 1 |
| `ts` | `TEXT` | `NOT NULL` | UTC ISO-8601, millisecond precision (same format as `runs.*_at`) |
| `kind` | `TEXT` | `NOT NULL` | one of `EVENT_KINDS`; validated in code, **no `CHECK` constraint** |
| `payload_json` | `TEXT` | `NOT NULL` | compact JSON object; `<= 32768` UTF-8 bytes |

- `UNIQUE(run_id, seq)` — the sequence is unambiguous per run and duplicate
  `seq` values are impossible.
- `seq` is **per run and starts at 1**. It is allocated as
  `COALESCE(MAX(seq), 0) + 1` for that `run_id`, computed **inside the same
  write transaction as the insert**, so two concurrent writers cannot claim the
  same number; a lost race surfaces as a `UNIQUE(run_id, seq)` violation rather
  than a silent duplicate or a silently skipped number.
- An index on `run_events(run_id, seq)` is part of the contract, for ordered
  reads (`WHERE run_id = ? ORDER BY seq`).
- `ON DELETE CASCADE` means deleting a `runs` row removes its events; this is
  what keeps a future pruning job purely a `runs`-side delete.

### Event kinds

`EVENT_KINDS = ("prompt", "llm_request", "tool_call", "tool_result", "stage", "output", "error")`
in `src/storage/run_store.py`.

- Validated **in code, not by a `CHECK` constraint**, so a new kind is a
  one-line Python change and never a migration.
- An unknown kind raises `ValueError` in `RunStore` (i.e. in
  `prepare_event_payload` / `append_event`). The recorder facade catches that
  `ValueError` and swallows it, so a bad instrumentation call can never take
  down the run it is recording.

### Event payload schema and caps

`payload_json` is always a JSON object with the keys below, serialized compactly
(`separators=(",", ":")`, `ensure_ascii=False`). Every string field has a hard
character cap applied **before** serialization, using `truncate_text`.

| Kind | Payload keys | Per-field caps |
|---|---|---|
| `prompt` | `chars` (int), `preview` (str), `run_column` (`"runs.prompt"`), `truncated` (bool) | `preview <= 500` chars |
| `llm_request` | `model` (str), `role` (str), `input_tokens` (int\|null), `output_tokens` (int\|null), `prompt_preview` (str) | `prompt_preview <= 2000` chars |
| `tool_call` | `tool` (str), `command` (str), `args` (`list[str]`\|null), `cwd` (str\|null) | `command <= 2000` chars |
| `tool_result` | `stream` (`"stdout"`\|`"stderr"`\|null), `line` (str), `exit_code` (int\|null), `duration_ms` (int\|null), `stdout` (str), `stderr` (str), `truncated` (bool), `dropped_lines` (int) | `line <= 1000`, `stdout <= 4000`, `stderr <= 4000` chars |
| `stage` | `stage` (str), `status` (str), `detail` (str\|null) | `detail <= 1000` chars |
| `output` | `chars` (int), `preview` (str), `run_column` (`"runs.output"`), `truncated` (bool) | `preview <= 500` chars |
| `error` | `type` (str), `message` (str), `traceback` (str\|null) | `message <= 2000`, `traceback <= 8000` chars |

Per-kind notes:

- `prompt` / `output` are **markers**, not copies: `chars` is the length of the
  full text as stored in the run column, `preview` is the first 500 chars,
  `run_column` points a reader at the canonical text, and `truncated` reports
  whether that column value itself was truncated on write.
- `tool_result` carries two shapes. A **streamed line event** sets `stream` to
  `"stdout"` or `"stderr"`, puts the line in `line`, and leaves `exit_code`,
  `duration_ms`, `stdout`, `stderr` null/empty with `truncated: false` and
  `dropped_lines: 0`. A **final event** carries `exit_code` and `duration_ms`,
  fills `stdout`/`stderr` with the head-capped aggregates, and sets `truncated`
  and `dropped_lines` (see the stream mapping section).
- `llm_request` is where per-request token counts live; `runs.tokens` is their
  run-level integer total.
- `error` is emitted alongside `runs.error`, which keeps the message for cheap
  list/detail reads without parsing event payloads.

**Hard cap:** after truncation, the serialized `payload_json` is **at most
32768 UTF-8 bytes** (measured with `len(payload_json.encode("utf-8"))`).
`prepare_event_payload` raises `ValueError` if a payload still exceeds that
after per-field truncation — it never writes an oversized row.

### Truncation convention

One convention, one implementation, one enforcement point.

- **Head only.** Keep the head of the text, drop the tail, append the marker
  `\n... [truncated N chars]` where `N` is the number of characters dropped, and
  set `truncated: true` in the payload (or report it from the return value).
- Implemented once as
  `truncate_text(text: str, max_chars: int) -> tuple[str, bool]` in
  `src/storage/run_store.py`, returning the possibly-truncated text and a
  `was_truncated` bool.
- Enforced for events by
  `prepare_event_payload(kind: str, payload: Mapping[str, Any]) -> str` in the
  same module: it validates `kind` against `EVENT_KINDS`, applies each per-kind
  per-field cap through `truncate_text`, serializes compact JSON, and raises
  `ValueError` if the result exceeds 32768 UTF-8 bytes. The recorder facade and
  every writer go through it, so no code path can store an over-cap payload.
- Run columns (`runs.prompt`, `runs.output`, `runs.error`) use the same
  `truncate_text` and the same marker, capped at 20000 / 20000 / 2000 chars.
- This is **not** the convention in `src/tools/cli_tools.py::_truncate_output`,
  which is symmetric (head + tail with `... [N character(s) omitted] ...`).
  That symmetric marker stays as-is for the tool result string returned to an
  agent, but it is **not** the run-registry convention; task-008 uses
  `truncate_text` for everything it writes into the registry.

### Canonical prompt and output storage

- `runs.prompt` and `runs.output` are the **canonical, single-source-of-truth**
  copies of the run's top-level prompt and final output. Each is capped at
  **20000 chars** using the same head-only `truncate_text` convention and marker.
- The `prompt` and `output` events are **lightweight markers** carrying only
  length (`chars`), a preview (`<= 500` chars), the `run_column` pointer, and
  `truncated`. They must **not** duplicate the full text — the event row exists
  to place the prompt/output on the run's timeline, not to hold a second copy.
- Consequence for readers: to render a run's prompt or output, read the column
  named by `run_column`; to order it in time, read the event.

### Token total and error column

- `runs.tokens INTEGER NULL` is a **single integer total** of input plus output
  tokens across the whole run. It is not a JSON breakdown column and there is no
  `input_tokens`/`output_tokens` pair on `runs`.
- Per-request `input_tokens` and `output_tokens` live **only** in the
  `llm_request` event payload. A reader that wants the breakdown replays the
  events; a reader that wants "how expensive was this run" reads one integer.
- `runs.error TEXT NULL` holds the **last** error message, head-capped at
  **2000 chars**, so list and detail views never have to scan `run_events` to
  answer "did this run fail, and why".

### Stream-to-event mapping

Owned by `src/tools/cli_tools.py` (task-008). Today `_run_command` captures
output only at exit and merges both streams; task-008 replaces that with line
streaming and the mapping below.

- **One `tool_result` event per non-empty output line**, emitted as
  `{"stream": "stdout" | "stderr", "line": <head-truncated to 1000 chars>, "exit_code": null}`
  (with `duration_ms` null, `stdout`/`stderr` empty, `truncated: false`,
  `dropped_lines: 0`). `stream` keeps stdout and stderr distinguishable.
- **Ordering** comes from `seq`, allocated from a **single writer thread** — the
  reader thread(s) push lines to one queue and the emitter assigns `seq` as it
  inserts, so interleaved stdout/stderr lines keep their observed order without
  the stderr reader ever writing concurrently.
- **One final `tool_result` event** per command invocation carrying `exit_code`
  and `duration_ms` (and the head-capped `stdout` 4000 / `stderr` 4000
  aggregates).
- **Cap:** at most
  `MAX_STREAM_EVENTS_PER_COMMAND = 200` streamed line events per command
  invocation. Once the cap is reached, line events stop; the final event is
  still emitted, with `truncated: true` and `dropped_lines` set to the number of
  lines dropped after the cap.
- A `tool_call` event precedes the streamed lines for the command, and blank
  lines are skipped (never emitted as events).

### Stale-row ownership

- Stale-running detection lives in **one shared, read-only helper** in
  `src/storage/run_store.py`:
  `find_stale_runs(now: datetime | None = None, *, threshold_seconds: int) -> list[RunRecord]`.
- It is used by the run board data layer and by any future tooling. **The UI
  must not define its own stale SQL** — no ad-hoc `SELECT ... WHERE status =
  'running'` in a UI module, no duplicated predicate.
- **Ownership split:** the numeric threshold and the pid-liveness rule are owned
  by the run board decision (task-002). They are passed in by callers
  (`threshold_seconds` is a required keyword-only argument). This document fixes
  only the ownership split and the helper's name and signature; it does not
  define the threshold value.
- `RunRecord` is the read type returned by `RunStore` for a `runs` row; both
  `find_stale_runs` and the board's list/detail reads return it.
- The helper is **read-only**: it reports candidates, it does not mutate rows.
  Closing a stale run is a separate `close_run` call made by the caller that
  decides the run is dead.

### Idempotent close semantics

`close_run(run_id: str, status: str, *, output: str | None = None, tokens: int | None = None, error: str | None = None, ended_at: datetime | None = None) -> bool`
in `src/storage/run_store.py`.

- The write is a conditional update of the form
  `UPDATE runs SET ... WHERE run_id = ? AND status = 'running'` — the
  `status = 'running'` predicate is the whole idempotency mechanism.
- Returns **`True`** when a row transitioned from `running` to a terminal state,
  **`False`** when the run was already terminal (or did not exist).
- **First close wins.** A terminal status is never overwritten; a second
  `close_run` call with a different status is a **logged no-op** returning
  `False`, not an error. This is what makes the launcher's `finally` block and a
  timeout/kill path safe to both fire.
- `status="running"` raises `ValueError` — a close may only move a run to
  `"succeeded"`, `"failed"`, or `"cancelled"`; any other value also raises
  `ValueError`.
- `ended_at` defaults to the current UTC millisecond timestamp when omitted;
  `output`, `tokens` and `error` are applied through the same caps and
  truncation convention as the rest of the contract.

### Retention deferral

Retention is **explicitly deferred**. There is no pruning, no TTL, no
`expires_at` column, no archive table and no `DELETE` path in scope for the
migration (task-003), `RunStore` (task-004), the launcher (task-007), the CLI
streaming work (task-008), or the board (task-009 / task-010). The registry
grows without bound until a separate retention decision is accepted.

The schema is nevertheless **forward-compatible with a future pruning job**, so
that job needs no schema change:

- `run_events.run_id` is `ON DELETE CASCADE`, so deleting a `runs` row removes
  its events in the same statement;
- `parent_run_id` has **no foreign key**, so deleting an old parent row is not
  blocked by, and does not cascade into, its children — children survive as
  orphaned roots;
- `seq` is scoped **per run**, so removing one run never disturbs another run's
  numbering, and ids are never reused, so a pruned id can never be recycled.

## Hard caps and limits

Every number this document fixes, in one table:

| Limit | Applies to |
|---|---|
| `32` hex chars | run id body after the `run_` prefix (`^run_[0-9a-f]{32}$`) |
| `500` chars | `prompt.preview`, `output.preview` |
| `1000` chars | `tool_result.line`, `stage.detail` |
| `2000` chars | `llm_request.prompt_preview`, `tool_call.command`, `error.message`, `runs.error` |
| `4000` chars | `tool_result.stdout`, `tool_result.stderr` |
| `8000` chars | `error.traceback` |
| `20000` chars | `runs.prompt`, `runs.output` (canonical columns) |
| `32768` UTF-8 bytes | serialized `run_events.payload_json`, after per-field truncation |
| `200` lines | `MAX_STREAM_EVENTS_PER_COMMAND`, streamed `tool_result` line events per command invocation |
| `1` | first `seq` value for a run (`COALESCE(MAX(seq), 0) + 1`) |

## Python surface these contracts fix

Names and signatures that downstream tasks must implement exactly as written:

| Name | Module | Signature | Task |
|---|---|---|---|
| `RUN_ID_PATTERN` | `src/runtime/run_context.py` | `RUN_ID_PATTERN: re.Pattern[str] = re.compile(r"^run_[0-9a-f]{32}$")` | task-005 |
| `new_run_id` | `src/runtime/run_context.py` | `new_run_id() -> str` | task-005 |
| `ENV_RUN_ID` | `src/runtime/run_context.py` | `ENV_RUN_ID = "AGENTIC_RUN_ID"` | task-005 |
| `ENV_PARENT_RUN_ID` | `src/runtime/run_context.py` | `ENV_PARENT_RUN_ID = "AGENTIC_PARENT_RUN_ID"` | task-005 |
| `ROLE_VALUES` | `src/storage/run_store.py` | `ROLE_VALUES = ("orchestrator", "task_expounder", "task_chunker", "task_groomer", "worker", "memory_manager", "other")` | task-004 |
| `EVENT_KINDS` | `src/storage/run_store.py` | `EVENT_KINDS = ("prompt", "llm_request", "tool_call", "tool_result", "stage", "output", "error")` | task-004 |
| `truncate_text` | `src/storage/run_store.py` | `truncate_text(text: str, max_chars: int) -> tuple[str, bool]` | task-004 |
| `prepare_event_payload` | `src/storage/run_store.py` | `prepare_event_payload(kind: str, payload: Mapping[str, Any]) -> str` | task-004 |
| `append_event` | `src/storage/run_store.py` | `append_event(run_id: str, kind: str, payload: Mapping[str, Any], *, ts: datetime \| None = None) -> int` | task-004 |
| `close_run` | `src/storage/run_store.py` | `close_run(run_id: str, status: str, *, output: str \| None = None, tokens: int \| None = None, error: str \| None = None, ended_at: datetime \| None = None) -> bool` | task-004 |
| `find_stale_runs` | `src/storage/run_store.py` | `find_stale_runs(now: datetime \| None = None, *, threshold_seconds: int) -> list[RunRecord]` | task-004 |
| `RunRecord` | `src/storage/run_store.py` | record type returned for a `runs` row | task-004 |
| `MAX_STREAM_EVENTS_PER_COMMAND` | `src/tools/cli_tools.py` | `MAX_STREAM_EVENTS_PER_COMMAND = 200` | task-008 |

`append_event` allocates the next per-run `seq` (`COALESCE(MAX(seq), 0) + 1`)
inside the write transaction, stores the output of `prepare_event_payload`, and
returns the assigned `seq`.

## Tasks bound by these contracts

This document is binding, not advisory. It fixes the vocabulary that these
tasks must use verbatim:

- **task-003** — the SQLite migration that creates `runs` and `run_events`
  (columns, keys, `CHECK` on `runs.status`, `UNIQUE(run_id, seq)`, the
  `run_events(run_id, seq)` index, `ON DELETE CASCADE`, no FK on
  `parent_run_id`, no `CHECK` on `role`/`pipeline`/`kind`) and the matching
  `EXPECTED_TABLES` entries.
- **task-004** — `RunStore`: `ROLE_VALUES`, `EVENT_KINDS`, `truncate_text`,
  `prepare_event_payload`, `append_event`, `close_run`, `find_stale_runs`,
  `RunRecord`.
- **task-005** — `src/runtime/run_context.py`: `RUN_ID_PATTERN`, `new_run_id`,
  `ENV_RUN_ID`, `ENV_PARENT_RUN_ID`.
- **task-006** — the recorder facade that swallows `ValueError` from an unknown
  event kind and delegates payload enforcement to `prepare_event_payload`.
- **task-007** — launcher lifecycle: mint the id with `new_run_id()`, insert the
  `running` row, inject `AGENTIC_RUN_ID` / `AGENTIC_PARENT_RUN_ID` alongside
  `TRACEPARENT`, and close idempotently with `close_run`.
- **task-008** — streamed `src/tools/cli_tools.py` output: Popen line streaming,
  stdout/stderr-distinguished `tool_result` events, the single writer thread,
  and `MAX_STREAM_EVENTS_PER_COMMAND = 200`.
- **task-009 / task-010** — the read-only run board's data layer and UI: render
  from `RunRecord`, display `pipeline/role` or `role`, and call
  `find_stale_runs` instead of defining stale SQL.

## Why one table for header and a separate event table

- A run's list/detail view needs one cheap row per run (`status`, `role`,
  `started_at`, `tokens`, `error`) without scanning its events; the timeline
  needs unbounded append-only rows. Splitting them keeps the list query an index
  scan on a small table and the timeline a range scan on `(run_id, seq)`.
- `runs` is what a launcher inserts at start and updates at close; `run_events`
  is what children append to mid-run. Two write patterns, two tables.
- `ON DELETE CASCADE` on the events and no FK on `parent_run_id` gives a clean
  ownership story: events belong to their run, sibling runs do not belong to
  each other.

## Why head-only truncation

- The head of a prompt, a command, or a log block is where the identity of the
  thing lives (the request, the command line, the first failure). The tail of an
  agent command's output is usually repeated progress noise.
- A symmetric head+tail marker (`_truncate_output`) is useful for a *human
  reading one tool result*, and it is retained there — but for a registry row it
  makes the stored length a lie about what was dropped and makes two
  implementations disagree about the marker text. One primitive, one marker,
  one byte budget that can actually be enforced.

## Consequences

- Every producer of run data shares one enforcement point
  (`prepare_event_payload`) and one truncation primitive (`truncate_text`); a
  reviewer can check the caps in one table in this document instead of in each
  writer.
- Payload caps make the worst-case `run_events` row bounded, so a runaway
  command cannot inflate the database with one row per megabyte of output — the
  200-line cap bounds the per-command event count, and the 4000-char `stdout` /
  `stderr` caps bound the final aggregate.
- The registry has no pruning yet: the database grows monotonically. That is a
  deliberate, recorded deferral, and the schema was chosen so the eventual
  pruning job needs no migration.
- `role` and `pipeline` will drift from `ROLE_VALUES` / the known pipeline list
  only through writer bugs, not through migrations; `"other"` absorbs unknowns
  and keeps per-role counts complete.
- Out of scope for this task: no migration SQL, no `RunStore` code, no
  `src/runtime/run_context.py`, no recorder facade, no launcher lifecycle or env
  propagation code, no `src/tools/cli_tools.py` instrumentation, no run board
  data layer or UI code, and no retention/pruning implementation — only this
  decision record. The stale-run numeric threshold and pid-liveness rule belong
  to the run board decision (task-002).
