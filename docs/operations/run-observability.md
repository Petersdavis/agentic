# Run observability operations

Operator guide for the agentic run registry (`runs` / `run_events`), the run-context
environment contract, the best-effort recorder, stale-running detection, the event
timeline, and the read-only run board UI.

Everything an operator needs is inline: every concrete value (environment variable
names, the stale threshold, the refresh interval, the startup command, the
stale-detection SQL) appears as a literal with a provenance line directly beneath
it naming the source file or decision record it comes from. All shell commands are
copy-pasteable from the **repository root** and use repo-relative paths.

Decision records this guide is written against:

- `docs/decisions/0001-run-registry-contracts.md` — registry schema, run id format,
  environment variables, per-field caps, event kinds, idempotent close, retention
  deferral.
- `docs/decisions/0002-run-board-ui.md` — run board delivery, read-only SQLite
  access, refresh interval, elapsed-time rule, stale-running rule.

---

## Run registry layout

The registry is two tables inside the existing SQLite database. They are created by
migration **version 5**, named `005_runs_and_run_events`.

*Provenance: `src/storage/schema.py` (`MIGRATION_005_RUNS_AND_RUN_EVENTS_SQL`,
registered as `version=5, name="005_runs_and_run_events"` in
`BUILTIN_MIGRATIONS` in `src/storage/migrations.py`).*

The shipped DDL, verbatim:

```sql
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    parent_run_id TEXT NULL,
    role TEXT NOT NULL,
    pipeline TEXT NULL,
    task_id TEXT NULL,
    attempt INTEGER NULL,
    status TEXT NOT NULL
        CHECK (status IN ('running', 'succeeded', 'failed', 'cancelled')),
    started_at TEXT NOT NULL,
    ended_at TEXT NULL,
    pid INTEGER NULL,
    host TEXT NULL,
    project TEXT NULL,
    conversation_id TEXT NULL,
    workspace TEXT NULL,
    branch TEXT NULL,
    model TEXT NULL,
    prompt TEXT NULL,
    output TEXT NULL,
    error TEXT NULL,
    tokens INTEGER NULL,
    metadata TEXT NULL
) STRICT;

CREATE TABLE IF NOT EXISTS run_events (
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    PRIMARY KEY (run_id, seq)
) STRICT;
```

*Provenance: `src/storage/schema.py`, `MIGRATION_005_RUNS_AND_RUN_EVENTS_SQL`.
Column order and completeness are also recorded in `src/storage/run_store.py`
(`_RUN_COLUMNS` = the 21 `runs` columns; `_EVENT_COLUMNS` = the 5 `run_events`
columns).*

### `runs` — one row per run

Primary key: **`run_id`** (`TEXT`). The table is `STRICT` and has **21** columns.

| Column | Null | Meaning for an operator |
|---|---|---|
| `run_id` | `PRIMARY KEY` | the run id, `run_<32 lowercase hex chars>` |
| `parent_run_id` | `NULL` | the launching run's id; **no foreign key**, deliberately |
| `role` | `NOT NULL` | one of `ROLE_VALUES` (see below); off-list values are coerced to `other` |
| `pipeline` | `NULL` | lowercase `snake_case` pipeline name, or `NULL` = not part of a named pipeline |
| `task_id` | `NULL` | plan task id, e.g. `task-004` |
| `attempt` | `NULL` | 1-based attempt number for that task |
| `status` | `NOT NULL` | one of the four status values (see below) |
| `started_at` | `NOT NULL` | UTC ISO-8601, millisecond precision |
| `ended_at` | `NULL` | UTC ISO-8601, millisecond precision; `NULL` while the run is open |
| `pid` | `NULL` | child process id, when the launcher knows it |
| `host` | `NULL` | hostname the run executed on |
| `project` | `NULL` | project id; unconstrained |
| `conversation_id` | `NULL` | conversation the run belongs to; unconstrained |
| `workspace` | `NULL` | worktree path the run executed in; unconstrained |
| `branch` | `NULL` | git branch the run executed on; unconstrained |
| `model` | `NULL` | model name, when the run made LLM calls; unconstrained |
| `prompt` | `NULL` | canonical top-level prompt, head-capped at `20000` chars |
| `output` | `NULL` | canonical final output, head-capped at `20000` chars |
| `error` | `NULL` | last error message, head-capped at `2000` chars |
| `tokens` | `NULL` | single integer total, input + output, across the whole run |
| `metadata` | `NULL` | free-form JSON text; unconstrained |

*Provenance: `src/storage/run_store.py` (`_RUN_COLUMNS`, `ROLE_VALUES`,
`_PROMPT_MAX_CHARS`, `_OUTPUT_MAX_CHARS`, `_ERROR_MAX_CHARS`);
`docs/decisions/0001-run-registry-contracts.md` amendments of 2026-12-20 and its
`runs` table section.*

Facts about `runs` that change how you read the board:

- **The only `CHECK` constraint is on `status`.** `role`, `pipeline` and the six
  context columns (`project`, `conversation_id`, `workspace`, `branch`, `model`,
  `metadata`) carry none, so an off-list value can only arrive through a writer bug
  — and `RunStore` coerces an unknown role to `other` before it is stored.
  *Provenance: `src/storage/run_store.py` (`_coerce_role`),
  `docs/decisions/0001-run-registry-contracts.md`.*
- **`parent_run_id` has no foreign key**, so an old parent row can be removed
  without blocking on, or cascading into, its children.
  *Provenance: `docs/decisions/0001-run-registry-contracts.md` (`runs` table,
  retention deferral).*
- **There is no heartbeat column and no `updated_at`.** `started_at` is the only
  timestamp basis for staleness.
  *Provenance: `docs/decisions/0001-run-registry-contracts.md` amendment of
  2026-12-20; `docs/decisions/0002-run-board-ui.md` section 5.*
- **Timestamps are generated in Python, never by a SQLite default**, as
  `YYYY-MM-DDTHH:MM:SS.mmmZ`, so string comparison equals time ordering.
  *Provenance: `src/storage/migrations.py` (`utc_now_iso`),
  `docs/decisions/0001-run-registry-contracts.md`.*

### Run status values

`runs.status` is closed by a `CHECK` constraint. Exactly four values exist:

```text
running, succeeded, failed, cancelled
```

*Provenance: `src/storage/schema.py` (the `CHECK` on `runs.status`) and
`src/storage/run_store.py` (`RUN_STATUSES`).*

| Value | Meaning |
|---|---|
| `running` | the row exists and the run has not closed |
| `succeeded` | the child exited with status 0 |
| `failed` | the child exited non-zero, or a hard error prevented completion |
| `cancelled` | the child was killed (timeout, signal, user abort) |

*Provenance: `docs/decisions/0001-run-registry-contracts.md` (run status values).*

`TERMINAL_RUN_STATUSES` is the three non-running values (`succeeded`, `failed`,
`cancelled`); `close_run` raises `ValueError` if asked to write `running`.
*Provenance: `src/storage/run_store.py` (`TERMINAL_RUN_STATUSES`, `close_run`).*

### `run_events` — append-only, ordered per run

Primary key: the **composite `(run_id, seq)`**. There is **no `id` column** and no
`created_at` column; the 5 columns are `run_id`, `seq`, `ts`, `kind`,
`payload_json`. A `runs` row deletion cascades to its events.

*Provenance: `src/storage/schema.py`
(`MIGRATION_005_RUNS_AND_RUN_EVENTS_SQL`), `src/storage/run_store.py`
(`_EVENT_COLUMNS`), `docs/decisions/0001-run-registry-contracts.md` amendment of
2026-12-20.*

- **`seq` is per run and starts at `1`.** Ordering of a run's timeline is by `seq`,
  and `seq` is allocated as `COALESCE(MAX(seq), 0) + 1` for that `run_id`,
  **inside the same write transaction as the insert**, so two writers cannot claim
  the same number.
  *Provenance: `src/storage/run_store.py` (`append_event`),
  `docs/decisions/0001-run-registry-contracts.md`.*
- **`kind` is validated in Python, not by a `CHECK` constraint.** The closed set is
  `prompt`, `llm_request`, `tool_call`, `tool_result`, `stage`, `output`, `error`.
  *Provenance: `src/storage/run_store.py` (`EVENT_KINDS`,
  `_validate_event_kind`).*
- **`payload_json` is a compact JSON object** bounded at `32768` UTF-8 bytes after
  per-field truncation (see *Event timeline*).
  *Provenance: `src/storage/run_store.py` (`_MAX_PAYLOAD_BYTES`,
  `prepare_event_payload`).*

### `role` values

`ROLE_VALUES` — the closed set writers coerce to:

```text
orchestrator, task_expounder, task_chunker, task_groomer, worker, memory_manager, other
```

*Provenance: `src/storage/run_store.py` (`ROLE_VALUES`).*

An unknown or missing role is stored as `other`, never as the off-list value.
*Provenance: `src/storage/run_store.py` (`_coerce_role`).*

---

## Environment contract

### Run id format

A run id is the literal prefix `run_` followed by 32 lowercase hexadecimal
characters, matching:

```text
^run_[0-9a-f]{32}$
```

*Provenance: `src/runtime/run_context.py` — `RUN_ID_PATTERN: re.Pattern[str] =
re.compile(r"^run_[0-9a-f]{32}$")`.*

`new_run_id()` returns `f"run_{uuid.uuid4().hex}"`. Only the launching process calls
it; a child must read its id from the environment, because minting one inside a
child would silently orphan the inner run from its launcher's row.
*Provenance: `src/runtime/run_context.py` (`new_run_id`);
`docs/decisions/0001-run-registry-contracts.md`.*

### The two environment variables

```text
AGENTIC_RUN_ID
AGENTIC_PARENT_RUN_ID
```

*Provenance: `src/runtime/run_context.py` — module constants `ENV_RUN_ID =
"AGENTIC_RUN_ID"` and `ENV_PARENT_RUN_ID = "AGENTIC_PARENT_RUN_ID"`. Also recorded
in `docs/decisions/0001-run-registry-contracts.md` (Environment variables).*

| Variable | Constant | Meaning |
|---|---|---|
| `AGENTIC_RUN_ID` | `ENV_RUN_ID` | the run id of this process itself |
| `AGENTIC_PARENT_RUN_ID` | `ENV_PARENT_RUN_ID` | the run id of the launching (parent) run |

`get_current_run_id()` requires `AGENTIC_RUN_ID` to be **set and** to fullmatch
`RUN_ID_PATTERN`. An absent, empty or malformed value means the process has **no run
context**; `AGENTIC_PARENT_RUN_ID` alone never creates one.
*Provenance: `src/runtime/run_context.py` (`get_current_run_id`);
`docs/decisions/0001-run-registry-contracts.md`.*

### How a launcher injects them into a child

`build_child_env(*, run_id, parent_run_id=None, base_env=None)` builds the child
environment:

- `base_env` (default `os.environ`) is **copied, never mutated**: `TRACEPARENT`,
  `TRACESTATE` and every unrelated variable are carried through unchanged.
- `AGENTIC_RUN_ID` is set to `run_id`.
- `AGENTIC_PARENT_RUN_ID` is set to `parent_run_id`, or — when that is omitted — to
  the run id the calling process itself was launched with.
- Any `AGENTIC_PARENT_RUN_ID` inherited from `base_env` is **removed** when no parent
  run id resolves, so a stale value cannot leak into an unrelated run.

*Provenance: `src/runtime/run_context.py` (`build_child_env`).*

The launcher/orchestrator layer is the **only** layer that sets these variables:

- `src/cli/orchestrator_runner.py` mints the id with `new_run_id()`, calls
  `build_child_env(...)` in `_prepare_child_run`, and passes the result to
  `subprocess.Popen(..., env=child.env)` — both for the streamed orchestrator
  subprocess (`run_orchestrator_stream`) and for the capture-mode entry point
  (`_run_child_with_run_lifecycle`).
- `src/tools/docker_tools.py` does the same for the `docker` client process, and
  additionally forwards the ids **into the container** as
  `-e AGENTIC_RUN_ID=<run_id>` / `-e AGENTIC_PARENT_RUN_ID=<parent_run_id>` via
  `_run_context_env_args`, on top of `_FORWARDED_ENV_KEYS`, which already carries
  `AGENTIC_RUN_ID`, `AGENTIC_PARENT_RUN_ID`, `TRACEPARENT` and `TRACESTATE`.

*Provenance: `src/cli/orchestrator_runner.py`, `src/tools/docker_tools.py`
(`_FORWARDED_ENV_KEYS`, `_run_context_env_args`).*

Children inherit the variables by ordinary process-environment inheritance, so
grandchildren of a launched child see them too. A child with **neither** variable
set is treated as having no run context: it runs normally, emits no run rows and no
run events, and does not mint an id.
*Provenance: `docs/decisions/0001-run-registry-contracts.md` (Environment
variables); `src/runtime/run_context.py`.*

### Coexistence with `TRACEPARENT`

```text
TRACEPARENT
TRACESTATE
```

*Provenance: `src/logger/tracer.py` — `TRACEPARENT_ENV = "TRACEPARENT"`,
`TRACESTATE_ENV = "TRACESTATE"`.*

The run-context variables **coexist** with the W3C trace variables without either
overwriting the other: `TRACEPARENT` / `TRACESTATE` use their own names, and
`build_child_env` copies the base environment unchanged before adding or removing
only `AGENTIC_RUN_ID` / `AGENTIC_PARENT_RUN_ID`. `TRACEPARENT` identifies a *span*;
the run id identifies a durable registry row. Both are forwarded together by
`src/tools/docker_tools.py` and `src/cli/orchestrator_runner.py`.
*Provenance: `src/runtime/run_context.py` (`build_child_env`);
`src/logger/tracer.py`; `docs/decisions/0001-run-registry-contracts.md`.*

### Who sets, who reads

| Layer | Files | Role |
|---|---|---|
| launcher / orchestrator | `src/cli/orchestrator_runner.py`, `src/tools/docker_tools.py` | **set** `AGENTIC_RUN_ID` / `AGENTIC_PARENT_RUN_ID` on children |
| instrumented tools | `src/tools/cli_tools.py`, `src/runtime/run_recorder.py` | **read** them via `get_current_run_id()` |

*Provenance: `src/runtime/run_context.py` module docstring ("the lookup and
injection helpers that a launcher and the run instrumentation share"),
`src/tools/cli_tools.py`, `src/runtime/run_recorder.py`.*

---

## Best-effort semantics

Run recording **never fails or blocks the observed pipeline**. Every registry write
goes through one of three wrappers in `src/runtime/run_recorder.py`:

- `safe_create_run(store, *args, **kwargs) -> str | None`
- `safe_finish_run(store, run_id, status, error=None) -> bool`
- `safe_append_event(store, kind, payload, *, run_id=None) -> bool`

*Provenance: `src/runtime/run_recorder.py`.*

- Each wrapper delegates once, catches only `Exception` (never `BaseException`),
  **logs a warning with `exc_info=True`**, and returns a falsy sentinel. There are
  no retries, no sleeps and no blocking: one attempt, then out of the way.
- Event payload contents are never logged; only the `run_id` and the `kind` are.
- An unknown event kind, and a payload that would exceed the 32768-byte cap, raise
  `ValueError` inside `RunStore`; the recorder swallows it, so a bad instrumentation
  call cannot take down the run it is recording and the event is simply lost.
- When the registry database cannot be opened, the launchers' `_resolve_run_store()`
  returns `None` and the launcher proceeds with **no run row** at all.

*Provenance: `src/runtime/run_recorder.py`; `src/cli/orchestrator_runner.py`
(`_resolve_run_store`); `src/tools/cli_tools.py` (`_resolve_run_store`);
`docs/decisions/0001-run-registry-contracts.md` (Event kinds).*

### A run row is closed on every exit path

`_exit_status()` in the launcher maps the child outcome onto a terminal status:

| Child outcome | `runs.status` |
|---|---|
| exit code `0` | `succeeded` |
| non-zero exit code | `failed` |
| killed child (negative return code / signal) | `cancelled` |
| user abort (interrupt / `Esc` / `Ctrl-C`) | `cancelled` |
| timeout (child killed) | `cancelled` |

*Provenance: `src/cli/orchestrator_runner.py` (`_exit_status`, `_exit_error`,
`_run_child_with_run_lifecycle`, `run_orchestrator_stream`).*

`close_run` is **idempotent**: it is a conditional update of the form
`UPDATE runs SET ... WHERE run_id = ? AND status = 'running'`, so the
`status = 'running'` predicate **is** the idempotency mechanism. It returns `True`
when a row moved from `running` to a terminal status and `False` when the run was
already terminal or unknown. **First close wins** — a second close with a different
status is a logged no-op, not an error.
*Provenance: `src/storage/run_store.py` (`close_run`);
`docs/decisions/0001-run-registry-contracts.md` (Idempotent close semantics).*

### What that means for an operator

- **Treat observability data as incomplete under failure.** A registry write that
  failed was logged and dropped; the run itself continued. A missing row, a missing
  event, or an unclosed row is an expected consequence of a degraded registry, not
  evidence that the work did not happen.
- **The source of truth for task results remains the task/plan stores**, not the run
  registry: `tasks` and `plans` (via `src/storage/task_store.py`) record what the
  work actually did. The run registry is observational telemetry about processes.
- **Known shipped gaps** (recorded in the code, not worked around here):
  `safe_finish_run` forwards only `error` to `close_run`, so `runs.output` and
  `runs.tokens` stay `NULL` for launcher-closed runs, and the orchestrator/docker
  launchers stamp `pid`, `host`, `project`, `workspace`, `branch`, `model` with a
  separate best-effort `UPDATE`.
  *Provenance: `src/cli/orchestrator_runner.py` (`_close_run_row`,
  `_stamp_run_row`); `src/tools/docker_tools.py` (`_open_run_row`).*

---

## Stale-running detection

### The threshold

```text
STALE_RUNNING_AFTER_S = 120.0
```

*Provenance: `src/ui/run_board_data.py` `STALE_RUNNING_AFTER_S = 120.0`; the value
`120.0` seconds is fixed by `docs/decisions/0002-run-board-ui.md` section 5.*

The stale helper takes an `int`, and the call site reconciles the two with
`int(STALE_RUNNING_AFTER_S)` — i.e. a threshold of `120` seconds.
*Provenance: `docs/decisions/0002-run-board-ui.md` section 5 (reconciliation table);
`src/ui/run_board_data.py` (`_STALE_THRESHOLD_SECONDS`).*

### The SQL statement

A staleness scan is **one SQL statement plus a Python filter**. This is that
statement, verbatim — the 21 `runs` columns spelled out, the single bind parameter
being `RUN_STATUS_RUNNING`, i.e. `'running'`:

```sql
SELECT run_id, parent_run_id, role, pipeline, task_id, attempt, status, started_at, ended_at, pid, host, project, conversation_id, workspace, branch, model, prompt, output, error, tokens, metadata FROM runs WHERE status = ? ORDER BY started_at ASC, run_id ASC;
```

*Provenance: `src/storage/run_store.py` — `RunStore.find_stale_runs` executes
`f"SELECT {_RUN_COLUMN_LIST} FROM runs WHERE status = ? ORDER BY started_at ASC, run_id ASC;"`
with the parameter `(RUN_STATUS_RUNNING,)`; `_RUN_COLUMN_LIST` is
`", ".join(_RUN_COLUMNS)`, expanded above.*

**There is no timestamp predicate in the SQL.** The `started_at` comparison is made
in Python, after the query returns, which is why the statement filters on `status`
only. Do not expect an `AND started_at < ...` clause in the code — there is none.
*Provenance: `src/storage/run_store.py` (`find_stale_runs`, lines after the
`connection.execute(...)` call).*

### The rule: older than the threshold **and** pid not provably alive

`find_stale_runs(now=None, *, threshold_seconds)` computes a cutoff of
`now - threshold_seconds`, formatted as a UTC ISO-8601 millisecond string, then for
each returned row:

1. **skip** the row if `started_at >= cutoff` (the row is not older than the
   threshold);
2. **skip** the row if the recorded pid is provably alive;
3. **otherwise** the row is stale.

*Provenance: `src/storage/run_store.py` (`find_stale_runs`); the conjunction is
deliberate and is recorded in `docs/decisions/0002-run-board-ui.md` section 5 ("a
`running` row is stale when it is older than the threshold AND its recorded pid is
not alive").*

So a `running` row is stale when it is **older than `120.0` seconds AND its recorded
pid is not provably alive**. It is **not** an either/or rule: a healthy long-running
child whose pid is alive is never flagged, however long it has run.

### The pid-liveness predicate

Liveness is probed with `os.kill(pid, 0)`:

| Probe result | Verdict |
|---|---|
| returns without raising | **alive** |
| raises `ProcessLookupError` (ESRCH, no such process) | **gone** |
| raises `PermissionError` (EPERM, the process exists but is another user's) | **alive** |
| raises any other `OSError` | **liveness undetermined** |

Liveness is also **undetermined** when:

- the recorded `pid` is `NULL`; or
- the recorded `host` is non-`NULL` and differs from the local hostname
  (`socket.gethostname()`). A `NULL` host counts as the local host.

When liveness is undetermined the fallback is the **timestamp-only** rule: the row
is stale purely because `started_at` is older than the threshold.
*Provenance: `docs/decisions/0002-run-board-ui.md` section 5 (The rule and
Fallbacks); `src/storage/run_store.py` (`_pid_is_alive`).*

The timestamp basis is `started_at` because `runs` has no `updated_at` and no
heartbeat column; the board does not invent one and does not require a migration.
*Provenance: `docs/decisions/0002-run-board-ui.md` section 5 (The timestamp basis);
`docs/decisions/0001-run-registry-contracts.md` amendment of 2026-12-20.*

### Detection is read-only — nothing is reaped

- Detection **mutates no rows**: it is a `SELECT` plus an in-Python `os.kill` probe.
  *Provenance: `src/storage/run_store.py` (`find_stale_runs`);
  `docs/decisions/0001-run-registry-contracts.md` (Stale-row ownership: "it reports
  candidates, it does not mutate rows").*
- **There is no automatic reaping, no status rewrite, and no cleanup job.** A stale
  row stays `status = 'running'` forever until the launcher that owns it calls
  `close_run`; if that launcher is already dead, nothing will ever close it.
  *Provenance: `docs/decisions/0002-run-board-ui.md` section 5 (alternatives:
  "Closing / reaping the stale row from the board — Rejected outright") and section
  6 (no writes of any kind).*

### Known shipped gaps in the board's staleness view

- The board's read path does not import `find_stale_runs`: because it may not
  construct a writable `SqliteStore`, `src/ui/run_board_data.py` re-implements the
  identical predicate per row as `classify_stale(status, started_at,
  last_activity_at, pid, *, now=None, host=None)` — same `int` threshold
  (`120` seconds), same `started_at` basis, same `os.kill(pid, 0)` rule and
  foreign-host fallback. `last_activity_at` is always passed `None` today.
  *Provenance: `src/ui/run_board_data.py` (module docstring, `classify_stale`,
  `_STALE_THRESHOLD_SECONDS`).*
- `docs/decisions/0002-run-board-ui.md` section 5 describes a
  `stale (pid unknown)` label for the undetermined-liveness case. The shipped board
  renders a single `stale` marker and no `stale (pid unknown)` wording, because the
  `BoardRun` projection carries no `pid` and no `host`.
  *Provenance: `src/ui/run_board.py` (Known limitations; `_STALE_MARKER = "stale"`).*

---

## Event timeline

### What gets appended, and from where

When a process has a run context (`AGENTIC_RUN_ID` set and valid), subprocess output
streamed by `src/tools/cli_tools.py::_run_command` is appended to `run_events` under
that run id, following the ADR 0001 stream-to-event mapping:

- **one `tool_call` event** at spawn (`tool`, `command`, `args`, `cwd`);
- **one `tool_result` event per non-empty output line**, with `stream` set to
  `"stdout"` or `"stderr"` and the line in `line`; **blank lines are skipped**;
- **one final `tool_result` event per command invocation**, carrying `exit_code`,
  `duration_ms`, and the captured `stdout` / `stderr` aggregates.

*Provenance: `src/tools/cli_tools.py` (`_run_command`, `_StreamEmitter`,
`_record_stream_event`); `docs/decisions/0001-run-registry-contracts.md`
(Stream-to-event mapping).*

Without a run context **no registry work happens at all** — the store is not even
resolved. `tool_call` and `tool_result` are the only kinds any shipped caller
appends today; the other `EVENT_KINDS` values are valid and accepted by `RunStore`,
but nothing in the shipped code writes them yet.
*Provenance: `src/tools/cli_tools.py` (`_run_command` docstring,
`_resolve_run_store`); `src/storage/run_store.py` (`EVENT_KINDS`).*

### Ordering

Events are ordered by the **per-run `seq`**, allocated as `COALESCE(MAX(seq), 0) + 1`
inside the insert transaction. Line ordering is preserved because the two reader
threads only *enqueue*, and a **single writer thread** (`_StreamEmitter._drain`)
drains that queue and assigns `seq`, so interleaved stdout/stderr lines keep their
observed order.
*Provenance: `src/storage/run_store.py` (`append_event`);
`src/tools/cli_tools.py` (`_StreamEmitter`); `docs/decisions/0001-run-registry-contracts.md`
(Stream-to-event mapping: ordering).*

Reads are `WHERE run_id = ? ORDER BY seq ASC`.
*Provenance: `src/storage/run_store.py` (`list_events`);
`src/ui/run_board_data.py` (`_RUN_EVENTS_SQL`).*

### Caps and truncation

- **Streamed line events per command: `200`.**
  `MAX_STREAM_EVENTS_PER_COMMAND = 200`. Once the cap is reached, line events stop;
  the final aggregate event is still emitted, with `truncated: true` and
  `dropped_lines` set to the number of lines dropped after the cap.
  *Provenance: `src/tools/cli_tools.py` (`MAX_STREAM_EVENTS_PER_COMMAND`,
  `_StreamEmitter._drain`, `_StreamEmitter.finish`).*
- **Per-kind, per-field character caps** applied before serialization:

  | Kind | Capped fields (chars) |
  |---|---|
  | `prompt` | `preview` `500` |
  | `llm_request` | `prompt_preview` `2000` |
  | `tool_call` | `command` `2000` |
  | `tool_result` | `line` `1000`, `stdout` `4000`, `stderr` `4000` |
  | `stage` | `detail` `1000` |
  | `output` | `preview` `500` |
  | `error` | `message` `2000`, `traceback` `8000` |

  *Provenance: `src/storage/run_store.py` (`_EVENT_FIELD_CAPS`); also tabulated in
  `docs/decisions/0001-run-registry-contracts.md` (Event payload schema and caps).*
- **Truncation is head-only**, implemented once as
  `truncate_text(text, max_chars)`, and the marker appended is
  `\n... [truncated N chars]` where `N` is the number of characters dropped.
  *Provenance: `src/storage/run_store.py` (`truncate_text`).*
- **Hard payload cap: `32768` UTF-8 bytes** on the serialized `payload_json`.
  `prepare_event_payload` raises `ValueError` rather than writing an oversized row;
  the recorder swallows that `ValueError`, so the event is dropped, not truncated
  further.
  *Provenance: `src/storage/run_store.py` (`_MAX_PAYLOAD_BYTES`,
  `prepare_event_payload`); `src/runtime/run_recorder.py`.*
- The **tool result string that is returned to an agent** is truncated by a
  *different* mechanic — symmetric head + tail, marker
  `... [N character(s) omitted] ...`, `DEFAULT_MAX_OUTPUT_CHARS = 20_000`, in
  `src/tools/cli_tools.py::_truncate_output`. That is the agent-facing result, not a
  registry row; do not confuse the two.
  *Provenance: `src/tools/cli_tools.py` (`_truncate_output`,
  `DEFAULT_MAX_OUTPUT_CHARS`); `docs/decisions/0001-run-registry-contracts.md`
  (Truncation convention).*

### Where the prompt, output and token counts live

The **canonical prompt and output text live on the run record**, not in events:

- `runs.prompt` — head-capped at `20000` chars;
- `runs.output` — head-capped at `20000` chars;
- `runs.error` — head-capped at `2000` chars;
- `runs.tokens` — one integer total (input + output) for the whole run.

*Provenance: `src/storage/run_store.py` (`_PROMPT_MAX_CHARS`, `_OUTPUT_MAX_CHARS`,
`_ERROR_MAX_CHARS`, `create_run`, `close_run`);
`docs/decisions/0001-run-registry-contracts.md` (Canonical prompt and output
storage; Token total and error column).*

The `prompt` and `output` events are **markers, not copies**: they carry only
`chars`, a `preview` of at most `500` characters, `run_column` (pointing at
`runs.prompt` / `runs.output`) and `truncated`. A per-request token breakdown, when
written, belongs to the `llm_request` payload (`input_tokens`, `output_tokens`); the
run-level total is the single integer `runs.tokens`.
*Provenance: `docs/decisions/0001-run-registry-contracts.md` (Event payload schema
and caps; Canonical prompt and output storage; Token total and error column).*

### How the timeline is rendered

Each timeline line is the event's **sequence number (right-aligned in 3 columns),
timestamp, kind, and a compact one-line JSON summary of the payload** with sorted
keys; the summary is cut to `120` characters with a trailing `…`.
*Provenance: `src/ui/run_board.py` (`_event_line`, `_summarise_payload`,
`_MAX_PAYLOAD_SUMMARY = 120`).*

---

## Starting the run board

### The command

`docs/decisions/0002-run-board-ui.md` section 1 fixes the subcommand name
`run-board` and its four flags (`--db PATH`, `--refresh-interval SECONDS`,
`--stale-after SECONDS`, `--once`), and names `--once` as "the CI- and
script-friendly path, and the one the task-011 operator docs demonstrate". The
decision record contains no literal shell command; the CLI usage line is recorded
verbatim in `src/cli/cli.py`:

```text
agentic run-board [--db PATH] [--refresh-interval SECONDS] [--stale-after SECONDS] [--once]
```

*Provenance: `src/cli/cli.py` (module docstring); `docs/decisions/0002-run-board-ui.md`
section 1 (Subcommand and flags).*

`agentic` there is the **argparse prog name**, not an installed console script —
`pyproject.toml` declares no `[project.scripts]` entry — so the runnable form is the
module invocation below. *Provenance: `src/cli/cli.py` (`build_arg_parser`,
`prog="agentic"`); `pyproject.toml`.*

The command an operator runs from the repository root (verified against a migrated
database; it renders one snapshot and exits `0`):

```bash
PYTHONPATH=src python3 -m ui.run_board --once
```

*Provenance: `src/ui/run_board.py` (`main`, `__main__` entrypoint);
`src/ui/run_board_data.py`; `docs/decisions/0002-run-board-ui.md` section 1
(`--once`).*

Drop `--once` to get the live `prompt_toolkit` panel instead of a single snapshot:

```bash
PYTHONPATH=src python3 -m ui.run_board
```

*Provenance: `src/ui/run_board.py` (`run_run_board`, `_run_interactive`).*

Harmless noise: Python prints a `RuntimeWarning` from `runpy` on stderr
("`'ui.run_board' found in sys.modules after import of package 'ui'`"). It does not
affect the output or the exit code.

### Flags

| Flag | Type | Default | Meaning |
|---|---|---|---|
| `--db PATH` | path | the path `storage.sqlite.resolve_db_path()` yields | registry database to observe |
| `--refresh-interval SECONDS` | float | `1.0` | repaint period; overrides `DEFAULT_REFRESH_INTERVAL_S` |
| `--stale-after SECONDS` | float | `120.0` | staleness threshold; echoed in the snapshot header |
| `--once` | flag | off | render a single snapshot as plain text and exit `0` |

*Provenance: `docs/decisions/0002-run-board-ui.md` section 1 (Subcommand and flags);
`src/cli/cli.py` (`build_arg_parser`); `src/ui/run_board_data.py`
(`DEFAULT_REFRESH_INTERVAL_S = 1.0`, `STALE_RUNNING_AFTER_S = 120.0`).*

`--refresh-interval` must be **positive**. A non-positive value is a **usage error
with exit code 2** — it is *not* silently clamped to a positive value, whatever an
older wording in the decision record suggests. Verified:

```bash
PYTHONPATH=src python3 -m ui.run_board --once --refresh-interval 0
```

prints
`run_board: error: argument --refresh-interval: must be a positive number of seconds: '0'`
and exits `2`.
*Provenance: `src/cli/cli.py` (`_positive_seconds`); `src/ui/run_board.py`
(`_positive_seconds`, `run_run_board` returning `2`).*

`--stale-after` is accepted and validated as a float and is echoed in the snapshot
header, but it does **not** change which rows are flagged stale: the classification
uses the data layer's `STALE_RUNNING_AFTER_S = 120.0` constant. A custom value is
inert today. *Provenance: `src/ui/run_board.py` (Known limitations); verified
behaviour of `run_run_board` + `ui.run_board_data`.*

`--db` resolves through the shared resolver, so the board and the writers can never
disagree about which file is the registry: explicit `--db`, then the `AGENTIC_DB_PATH`
environment variable, then `<repository root>/db/agentic.db`
(`DEFAULT_DB_RELATIVE_PATH = "db/agentic.db"` in `src/storage/schema.py`).
*Provenance: `src/storage/sqlite.py` (`resolve_db_path`);
`docs/decisions/0002-run-board-ui.md` section 1 (Database path resolution).*

### Prerequisite: the database must already be migrated

The board **never creates and never migrates** the database. The registry tables come
from migration version `5` (`005_runs_and_run_events`), so the database must have
been migrated by the writable store before the board has anything to show. Check it
from the repository root:

```bash
PYTHONPATH=src python3 - <<'PY'
import sqlite3
from storage.sqlite import resolve_db_path

path = str(resolve_db_path())
print("database:", path)
try:
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=0.1)
    versions = [
        row[0]
        for row in connection.execute(
            "SELECT version FROM schema_migrations ORDER BY version ASC;"
        )
    ]
    tables = [
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name IN ('runs', 'run_events') ORDER BY name;"
        )
    ]
    connection.close()
except sqlite3.OperationalError as error:
    print("not usable:", error)
else:
    print("schema_migrations versions:", versions)
    print("registry tables present:", tables)
PY
```

A migrated registry prints `schema_migrations versions: [1, 2, 3, 4, 5, 6]` and
`registry tables present: ['run_events', 'runs']`. *Provenance: `src/storage/migrations.py`
(`BUILTIN_MIGRATIONS`, `ensure_migrations_table`, `applied_migrations`);
`src/storage/schema.py` (`EXPECTED_TABLES`).*

### Read-only access behaviour

Every refresh tick opens a **short-lived** read-only connection, reads, and closes it:

```text
sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=0.1)
PRAGMA query_only = ON
```

*Provenance: `docs/decisions/0002-run-board-ui.md` section 2;
`src/ui/run_board_data.py` (`_READ_ONLY_TIMEOUT_S = 0.1`, `_open_read_only`) opening
through `src/storage/connection.py` (`connect_enforced(..., read_only=True,
timeout=0.1)`), which also enables `PRAGMA foreign_keys = ON` for the connection.*

The behaviour an operator should rely on:

- **The UI never writes.** No `INSERT` / `UPDATE` / `DELETE`, no write pragma, no
  migration, no file or directory creation, no log or state file. `mode=ro` without
  `create` makes SQLite refuse to create the file.
- **A missing database renders the empty board and exits `0`**, with a
  `database not found: <path> (showing the empty board)` notice above an empty
  table. A mistyped `--db` therefore renders the empty state and the path stays
  absent.
- **`":memory:"` is treated exactly like a missing database**: empty board, exit `0`,
  nothing opened.
- **A locked / busy database (`SQLITE_BUSY`) does not produce an error banner.** Every
  read degrades to an empty result, so the tick renders the empty board and the
  panel keeps refreshing; the next successful tick repopulates it.
- **Interactive quit exits `0`**: `q` or `Ctrl-C`.

*Provenance: `docs/decisions/0002-run-board-ui.md` sections 1, 2, 3 and 6;
`src/ui/run_board_data.py` (`_with_read_only`); `src/ui/run_board.py`
(`_empty_notice`, `_BoardState.tick`, `_run_interactive`, `run_run_board`).*

### Exit codes

| Situation | Behaviour | Exit code |
|---|---|---|
| database file missing | empty state + notice | `0` |
| registry tables absent | empty state | `0` |
| `--once` snapshot rendered | print snapshot | `0` |
| interactive session, operator quits (`q` / `Ctrl-C`) | exit the panel | `0` |
| invalid flag value (e.g. `--refresh-interval 0`) | usage error on stderr | `2` |

*Provenance: `docs/decisions/0002-run-board-ui.md` section 1 (Exit behaviour);
`src/ui/run_board.py` (`run_run_board`).*

---

## Interpreting the board

### Snapshot header

```text
run board  db=/path/to/registry.db  snapshot=2026-12-20T17:43:43.250Z  stale-after=120s
```

- `db=` — the resolved database path actually being read. If this is not the file
  your writers use, you are looking at the wrong registry.
- `snapshot=` — the instant this snapshot's `now` was taken (UTC ISO-8601,
  milliseconds). Every elapsed value and every stale flag in the snapshot is computed
  against this one instant.
- `stale-after=` — the `--stale-after` value echoed back, default `120.0` rendered as
  `120s`. Remember it is echoed only; classification uses `120.0`.

*Provenance: `src/ui/run_board.py` (`_render_snapshot`).*

In the interactive panel the header instead reads
`run board  db=...  snapshot=...  refresh=1s  selected=<run id>  up/down: select   q: quit`,
so the live panel shows the refresh interval rather than the stale threshold.
*Provenance: `src/ui/run_board.py` (`_run_interactive`, `header_text`).*

### Board columns

The shipped board table has seven columns:

```text
RUN ID  ROLE/PIPELINE  TASK  STATUS  ELAPSED  ATTEMPT  STALE
```

*Provenance: `src/ui/run_board.py` (`_BOARD_HEADERS`).*

| Column | Source | How to read it |
|---|---|---|
| `RUN ID` | `runs.run_id` | the `run_<32 hex>` id; the key for the detail pane and for `runs`/`run_events` lookups |
| `ROLE/PIPELINE` | `runs.pipeline`, `runs.role` | `pipeline/role` when `pipeline` is set (e.g. `task_groomer/worker`), otherwise `role` alone (e.g. `other`) |
| `TASK` | `runs.task_id` | the plan task id, or `—` when the launcher recorded none |
| `STATUS` | `runs.status` | `running` / `succeeded` / `failed` / `cancelled` |
| `ELAPSED` | derived (see below) | `h:mm:ss` or `m:ss`, or `—` when unknown |
| `ATTEMPT` | `runs.attempt` | the 1-based attempt number, or `—` |
| `STALE` | derived (see below) | the literal `stale` for a stale `running` row, otherwise blank |

*Provenance: `src/ui/run_board.py` (`_board_cells`, `_role_label`, `_STALE_MARKER`);
`docs/decisions/0001-run-registry-contracts.md` (Role and pipeline columns:
display `pipeline/role` when set).*

An absent value renders as an em dash `—`; the `STALE` cell is blank rather than `—`
when the row is not stale.

Rows are ordered `started_at` descending with `run_id` descending as the tie-break,
so the newest run is first and a snapshot is deterministic. The board lists every
row in the table (there is no row limit).
*Provenance: `src/ui/run_board_data.py` (`_BOARD_RUNS_SQL`, `list_board_runs`).*

When there are no rows, the board prints its header, a separator line, and
`no runs recorded`. *Provenance: `src/ui/run_board.py` (`_EMPTY_STATE_MESSAGE`).*

### Elapsed time for active runs

| Run state (`runs.status`) | Elapsed value |
|---|---|
| non-terminal (`status = 'running'`) | `now_utc - started_at`, **recomputed on every refresh tick** |
| terminal (`succeeded` / `failed` / `cancelled`) | `ended_at - started_at` |

*Provenance: `docs/decisions/0002-run-board-ui.md` section 4 (Elapsed time for
active runs); `src/ui/run_board_data.py` (`_elapsed_seconds`).*

- The value is **derived, never stored**: nothing is written to the database and
  nothing is cached across ticks.
- `ended_at` is `NULL` for an active run, so the active branch never reads it. A
  terminal row whose `ended_at` is unexpectedly `NULL` is a contract violation and
  renders `—` rather than a fabricated duration.
- A negative difference (clock skew between the writing host and the board's host)
  is clamped to `0`.
- **Display format:** `h:mm:ss` when the duration is at least one hour (hours are not
  zero-padded and not wrapped at 24), `m:ss` otherwise. Sub-second precision is never
  displayed.

*Provenance: `docs/decisions/0002-run-board-ui.md` section 4;
`src/ui/run_board.py` (`_format_elapsed`).*

### Live refresh interval

```text
DEFAULT_REFRESH_INTERVAL_S = 1.0
```

*Provenance: `src/ui/run_board_data.py` `DEFAULT_REFRESH_INTERVAL_S = 1.0`;
`docs/decisions/0002-run-board-ui.md` section 3 fixes one snapshot per second,
overridable with `--refresh-interval`.*

One in-process `asyncio` / `prompt_toolkit` timer sleeps the interval, performs one
read tick, repaints, and repeats until the operator quits. Each tick opens a
short-lived read-only connection and closes it, so the board holds no handle and no
read transaction between ticks. A tick captures **one** snapshot (board rows, the
selected run's detail, the per-role counts) and repaints from it, so a repaint never
mixes rows from two reads. Selection is kept stable by `run_id` across ticks and
clamps to the first (newest) row when the selected run disappears.
*Provenance: `src/ui/run_board.py` (`_refresh_task`, `_BoardDataSource.read`,
`_BoardState.tick`); `docs/decisions/0002-run-board-ui.md` section 3.*

### Detail pane

The detail pane carries the run's field summary plus its **prompt**, **output**,
**tool-call timeline** and **error**. For the selected run (the newest row by default;
move with `up`/`down` or `k`/`j` in the live panel) the pane shows, in this order:

```text
Run:            runs.run_id
Role/Pipeline:  pipeline/role
Task:           runs.task_id
Status:         runs.status
Elapsed:        derived, as above
Attempt:        runs.attempt
Started:        runs.started_at
Ended:          runs.ended_at  (— while running)
Stale:          stale / no

Prompt:
  <runs.prompt, or (none)>

Output:
  <runs.output, or (none)>

Error:
  <runs.error, or (none)>

Timeline:
  <one line per run_events row, ordered by seq>
```

*Provenance: `src/ui/run_board.py` (`_detail_header_lines`, `render_run_detail`,
`_labelled_block`).*

- The **prompt**, **output** and **error** blocks read the canonical columns on the
  run record; an empty value renders `(none)`.
- The **tool-call timeline** is the run's `run_events` rows ordered by `seq`: each
  line is `seq  ts  kind  <compact payload JSON>`, the payload summary capped at `120`
  characters with a trailing `…`. A run with no events renders `(no events)`.
- In `--once` mode the detail pane is printed only when the board has at least one
  row; a run with no selected detail renders `no run selected`.

*Provenance: `src/ui/run_board.py` (`_event_line`, `_summarise_payload`,
`_NO_EVENTS_MESSAGE`, `_NO_DETAIL_MESSAGE`, `_MISSING_TEXT`, `_render_snapshot`).*

A real `--once` snapshot against a migrated database looks like this (ids and
timestamps vary; rows elided):

```text
run board  db=/home/.../db/agentic.db  snapshot=2026-12-20T17:43:43.250Z  stale-after=120s

RUN ID                                ROLE/PIPELINE  TASK  STATUS     ELAPSED  ATTEMPT  STALE
------------------------------------  -------------  ----  ---------  -------  -------  -----
run_f2027dd2fc7b418e9b55fb560ef031c8  other          —     running    0:00     1
run_5710697e4cac4719949e33612e4a77db  other          —     succeeded  0:00     1
...

ROLE   ACTIVE  INACTIVE  INSTANCES
-----  ------  --------  ---------
other  1       19        20

Run: run_f2027dd2fc7b418e9b55fb560ef031c8
Role/Pipeline: other
Task: —
Status: running
Elapsed: 0:00
Attempt: 1
Started: 2026-12-20T17:43:42.650Z
Ended: —
Stale: no

Prompt:
  (none)

Output:
  (none)

Error:
  (none)

Timeline:
  (no events)
```

*Provenance: output of `PYTHONPATH=src python3 -m ui.run_board --once`, rendered by
`src/ui/run_board.py` (`_render_snapshot`).*

### Per-role counts

```text
ROLE  ACTIVE  INACTIVE  INSTANCES
```

*Provenance: `src/ui/run_board.py` (`_COUNT_HEADERS`).*

- **`ACTIVE`** — rows whose `status = 'running'` **and** which are not flagged stale.
- **`INACTIVE`** — every other row: terminal runs, **and** `running` rows that the
  staleness predicate flags (a stale run counts as inactive, not active).
- **`INSTANCES`** — total rows in the bucket.
- Counting groups by the stored `runs.role` value **only** (never by
  `pipeline || role`), so a `task_groomer/worker` row is counted under `worker`. A
  `NULL` role is its own bucket and renders as `—`, sorted last. (For contrast, the
  library helper `RunStore.role_counts` buckets `NULL` and off-list roles into
  `other`; the board's own counts read the stored value verbatim.)
- When there are no rows at all, the table prints `no runs recorded`.

*Provenance: `src/ui/run_board_data.py` (`get_role_counts`, `RoleCount`);
`src/ui/run_board.py` (`render_role_counts`); `src/storage/run_store.py`
(`role_counts`, `_ROLE_BUCKET_SQL`);
`docs/decisions/0001-run-registry-contracts.md` (aggregation groups by `role`
only).*

---

## Retention

**Retention and pruning are deferred and are not implemented by this feature.**

- Run rows and run events **accumulate**; the registry grows without bound until a
  separate retention decision is accepted.
- **No automatic cleanup runs.** There is no pruning job, no TTL, no `expires_at`
  column, no archive table, and no `DELETE` path anywhere in the shipped migration,
  `RunStore`, launcher, CLI streaming or run board.
- There is **no retention command, job or configuration** to set — none exists, so
  none is documented here.
- The schema is nevertheless forward-compatible with a future pruning job, so that
  job will need no migration: `run_events.run_id` is `ON DELETE CASCADE` (deleting a
  `runs` row removes its events in the same statement), `parent_run_id` has no
  foreign key (an old parent can be removed without blocking on or cascading into its
  children), and `seq` is scoped per run (removing one run never disturbs another
  run's numbering; ids are never reused, so a pruned id can never be recycled).

*Provenance: `docs/decisions/0001-run-registry-contracts.md` (Retention deferral);
`src/storage/schema.py` (`MIGRATION_005_RUNS_AND_RUN_EVENTS_SQL`);
`docs/decisions/0002-run-board-ui.md` (Consequences: "no retention or pruning").*

---

## Troubleshooting

### Empty board with a migrated database

The board shows `no runs recorded` even though the registry tables exist.

1. **Check that `db=` in the header is the file your writers use.** Compare it with
   the resolution order: explicit `--db`, then `$AGENTIC_DB_PATH`, then
   `<repository root>/db/agentic.db`. Run the migration-check snippet in *Starting
   the run board* to print the resolved path, the applied migrations and whether
   `runs` / `run_events` exist.
   *Provenance: `src/storage/sqlite.py` (`resolve_db_path`);
   `docs/decisions/0002-run-board-ui.md` section 1.*
2. **Confirm the writers actually had a run context.** A tool call made in a process
   where `AGENTIC_RUN_ID` is unset (or malformed) produces no rows at all — the
   launcher is the only layer that creates rows and only it mints run ids.
   *Provenance: `src/runtime/run_context.py`; `src/cli/orchestrator_runner.py`;
   `src/tools/docker_tools.py`.*
3. **Check the migration version.** Registry tables arrive in migration `5`
   (`005_runs_and_run_events`); a database below that renders the empty board, not an
   error. *Provenance: `src/storage/migrations.py` (`BUILTIN_MIGRATIONS`).*
4. **A busy database also renders empty** — see the next case. Re-run `--once` a
   moment later.

### Board showing an error or blank after `SQLITE_BUSY`

The shipped behaviour is **an empty board, not an error banner**. Every read helper in
`src/ui/run_board_data.py` catches `sqlite3.OperationalError` (busy, locked, missing
file, missing tables, `:memory:`) and degrades to the empty result (`[]` or `None`),
so a locked database produces a board that prints `no runs recorded` for that tick
and keeps going. There is no traceback and no non-zero exit.

- In `--once` mode: the snapshot is simply empty; exit code is `0`. Re-run it.
- In the live panel: the next tick (one second later by default) re-reads and
  repopulates the board. The panel never exits on a read error.
- Only a `sqlite3.Error` raised *out* of the data layer would make the panel keep the
  previous snapshot on screen; the data layer converts busy/locked conditions to an
  empty result first, so in practice you see an empty board, not a frozen one.

*Provenance: `src/ui/run_board_data.py` (`_with_read_only`, module docstring
"Degraded reads"); `src/ui/run_board.py` (`_BoardState.tick`, `_current`);
`docs/decisions/0002-run-board-ui.md` section 3 (SQLITE_BUSY / locked tolerance).*

### A run displayed as `running` but stale

A stale `running` row means: the row is older than the threshold (`120.0` seconds,
i.e. `120` seconds) **and** its recorded pid is not provably alive. Typical causes:

- the launcher was killed (e.g. `SIGKILL`) before it could call `close_run`, so the
  row never closed;
- the row was written with a `NULL` pid, or on another host, so liveness is
  undetermined and the timestamp rule decided on its own;
- the child exited but the launcher's close was lost to a registry failure
  (best-effort writes are logged and dropped).

What does **not** help: passing `--stale-after`. The flag is echoed in the header but
classification uses the `120.0` constant, so a different value will not change the
flag. There is also no `stale (pid unknown)` label on the board — only `stale`.

There is **no automatic reaping and no status rewrite**: the board never closes,
cancels or repairs a row. Only the owning launcher's `close_run` can move the row to
a terminal status, and `close_run` is first-close-wins, so a run left stale by a dead
launcher will stay `running`.
*Provenance: `src/storage/run_store.py` (`find_stale_runs`, `_pid_is_alive`,
`close_run`); `src/ui/run_board_data.py` (`classify_stale`,
`STALE_RUNNING_AFTER_S`); `src/ui/run_board.py` (Known limitations);
`docs/decisions/0002-run-board-ui.md` section 5.*

### Instrumentation missing events because the environment variables were not set

Symptom: the run row exists but the timeline shows `(no events)`, or a tool command
produced no run rows at all.

- `get_current_run_id()` returns `None` unless `AGENTIC_RUN_ID` is **set and** matches
  `^run_[0-9a-f]{32}$`. `AGENTIC_PARENT_RUN_ID` alone never creates a run context.
- With no run context, `src/tools/cli_tools.py::_run_command` records nothing at all
  — it does not even resolve the registry store — so no `tool_call` / `tool_result`
  events are appended.
- Check the child's environment with
  `echo "$AGENTIC_RUN_ID" "$AGENTIC_PARENT_RUN_ID"`: the first value must be a
  `run_<32 hex>` id matching `^run_[0-9a-f]{32}$`; the second may legitimately be
  empty for a root run. A launcher injects both with `build_child_env(...)`; if you
  invoke a tool by hand from a shell, they are not set unless you set them.
- For runs launched through Docker, the ids must reach the **container** as
  `-e AGENTIC_RUN_ID=...` args (the container has its own environment).
- An empty timeline is also normal for a launcher that is not a `cli_tools` command:
  `tool_call` / `tool_result` are only emitted by streamed `cli_tools` subprocess
  output, and no shipped caller appends the other event kinds.
- A single event can also be missing because its payload was rejected: an unknown
  kind or an over-`32768`-byte payload raises `ValueError` inside `RunStore` and the
  recorder swallows it, logging a warning rather than failing the run.

*Provenance: `src/runtime/run_context.py` (`get_current_run_id`, `RUN_ID_PATTERN`);
`src/tools/cli_tools.py` (`_run_command`, `_resolve_run_store`);
`src/tools/docker_tools.py` (`_run_context_env_args`);
`src/runtime/run_recorder.py`; `src/storage/run_store.py`
(`prepare_event_payload`).*

### `--refresh-interval 0` (or any non-positive value) is rejected

It is a usage error, not a clamp: argparse prints
`error: argument --refresh-interval: must be a positive number of seconds: '0'` and
exits `2`. Use a positive number of seconds, e.g. `--refresh-interval 2`.
*Provenance: `src/cli/cli.py` (`_positive_seconds`); `src/ui/run_board.py`
(`_positive_seconds`, `run_run_board`).*

### A "database not found" notice on an empty board

The path printed in the notice is the path that was resolved and not found. The board
never creates it, so a typo in `--db` or a stale `AGENTIC_DB_PATH` shows this notice
rather than an error; fix the path or unset the variable.
*Provenance: `src/ui/run_board.py` (`_empty_notice`);
`docs/decisions/0002-run-board-ui.md` section 1.*
