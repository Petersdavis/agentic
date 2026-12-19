# 0003 — Active project context via process environment variables

- **Status:** accepted
- **Date:** 2026-12-19
- **Scope:** agentic repository (agent harness, CLI session, layer-1 pipelines)
- **Related:** `docs/decisions/0001-run-registry-contracts.md` (`AGENTIC_RUN_ID`,
  `AGENTIC_PARENT_RUN_ID`), `docs/SPEC.md`

## Context

Every tool call the master agent and the orchestrator make that reaches a
pipeline or a role is a **new child process**:

- `src/tools/cli_tools.py` `run_pipeline(...)` → `src/pipelines/<pipeline>.py --project <id>`
- `src/tools/cli_tools.py` `run_agent(...)` → `src/exec_agent.py <role>.agents.md`
- `src/cli/orchestrator_runner.py` → `src/orchestrator_agent.py --project <id>`

Today the project is passed as an **LLM-supplied tool argument**, and the
failure mode is silent: `--project vote_social` was used to groom work that
belonged to the `agentic` repository. The id was valid, so nothing rejected it;
tasks were written into the wrong plan (colliding with existing ids), the
groomer read the wrong project's memories, and it invented file paths that do
not exist in this repository. `run_agent(role, prompt)` has no project
parameter at all, and the child only learns the project from prompt text.

Process environment is already the transport for cross-process identity in
this codebase: `TRACEPARENT` is exported by `src/cli/orchestrator_runner.py`
and forwarded by `src/tools/docker_tools.py` (`_FORWARDED_ENV_KEYS`), and
`docs/decisions/0001-run-registry-contracts.md` fixes `AGENTIC_RUN_ID` /
`AGENTIC_PARENT_RUN_ID` for runs.

## Decision

**The active project is tracked in Python as process environment variables and
read by the tool context before any child process is invoked.**

### Variables

| Variable | Meaning |
|---|---|
| `AGENTIC_PROJECT_ID` | canonical project id (the `projects.id` slug) |
| `AGENTIC_PROJECT_ROOT` | absolute repository root (the `projects.path` value) |
| `AGENTIC_PLAN_ID` | the plan id (the `projects.plan_id` value) |

Set by the process that owns the session (`Cli.active_project` from
`/project`, resolved through the SQLite `projects` registry) and inherited by
every child it spawns. A blank or whitespace value counts as unset.

### Resolution order

For any tool that needs a project (`run_pipeline`, `run_agent`, and the
plan-scoped task tools):

1. **explicit argument**, when non-empty;
2. otherwise **`AGENTIC_PROJECT_ID`** from the process environment;
3. otherwise **error** — no default, no guessing, no silent fallback.

### Override and echo

- An explicit argument that differs from `AGENTIC_PROJECT_ID` is a deliberate
  override: it is allowed, but flagged (`overridden = True`) and echoed.
- Every tool result states the resolved context, e.g.
  `project=agentic root=/home/pdavis/dev/agentic plan_id=agentic`.
- The resolved value is validated against the `projects` registry; an unknown
  id fails fast with an error listing the valid project ids.
- Telemetry records both requested and resolved values; the run registry
  (task-001) stamps the resolved project onto the run row.

### Child process plumbing

- The spawning call passes the child environment **explicitly** as a snapshot
  (`env=` argument), not by relying on implicit inheritance; `os.environ` is
  never mutated by a tool call.
- The three `AGENTIC_PROJECT_*` keys are added to `_FORWARDED_ENV_KEYS` in
  `src/tools/docker_tools.py` so `docker_exec` children inherit the same
  context.

## Why environment, not only an explicit parameter

- The LLM fills in the parameter from its own context, which can be stale or
  about a different project — the failure we are fixing is a *valid but wrong*
  id, which cannot be caught by validation alone.
- Every required identifier is another thing to mis-copy; the project is a
  property of the session, not of the individual call.
- Env is per-process, so a snapshot taken at spawn time stays correct for the
  lifetime of the child even if the session later switches project.

## Why the parameter still exists

- Env is process-global: it is the right default for a spawn-per-call model,
  but it cannot express a per-call override (cross-project queries, tests,
  future concurrent tool calls in one process).
- An explicit argument is visible in tool-call logs; a resolved-from-env value
  is not, which is why the echo (above) is mandatory.

## Consequences

- `run_pipeline(project=...)` and `run_agent(project=...)` become **optional**;
  the existing hard error "run_pipeline requires a non-empty project id" is
  replaced by the resolution above (error only when neither argument nor env
  supplies a project).
- `/project <name>` sets `Cli.active_project` **and** exports the
  `AGENTIC_PROJECT_*` variables; an unknown name is reported as an error instead
  of being accepted.
- Environment variables are plumbing for *code*; the model never sees them, so
  prompts still carry a rendered project block (project id, root, plan id) so
  the model knows which repository it is reasoning about.
- Plan-scoped role tools (`get_plan`, `pending_tasks`, `set_task_status`, …)
  bind `plan_id` at tool-construction time from `AGENTIC_PLAN_ID`; an optional
  explicit argument remains for cross-plan calls.
- Out of scope: the run registry schema and its columns (tasks 001–011),
  telemetry/LGTM, the observability UI, and orchestrator task selection/merge
  logic.
