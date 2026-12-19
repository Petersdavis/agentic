# 0004 — Project-scoped conversations in the main process (in-memory registry)

- **Status:** accepted
- **Date:** 2026-12-19
- **Scope:** agentic repository (CLI session, `src/main.py`, `MasterAgent` thread selection)
- **Related:** `docs/decisions/0003-project-context-env.md`, `src/master_agent.py`,
  `src/cli/cli.py`, `src/main.py`

## Context

The master agent's conversation state is a LangGraph checkpoint keyed by
`thread_id`. Today the CLI always uses the single default thread
(`MasterAgent(thread_id="master")`; `agent.chat(prompt)` calls
`send(prompt, thread_id=None)` → `"master"`), while the selected project is a
single `Cli.active_project` string set by `/project <name>`
(`src/cli/cli.py:_handle_project`).

So in one session:

- switching projects with `/project` switches the tool-call target but **not**
  the conversation: turns about `vote_social` and turns about `agentic` share
  one history, and switching back cannot "resume" either context — the history
  is a blend;
- `/run`'s post-orchestrator summary (`agent.chat(build_summary_prompt(...))`)
  also lands in that shared history.

`MasterAgent.send` already accepts a per-call `thread_id`, and its
`MemorySaver` checkpointer stores one independent state per thread, so the
storage primitive for per-project conversations already exists — it is just not
used.

## Decision

The **main process keeps an in-memory registry mapping `project_id` to a
conversation thread id**. It is a plain Python dict for the lifetime of the
process (session); no SQLite table, no persistence across restarts.

### Shape

```
ConversationRegistry
  project_id : str | None  ->  thread_id : str      # "master:<project_id>"
```

- The registry owns the mapping and the per-entry metadata
  (`thread_id`, `created_at`, `last_used_at`).
- `thread_id_for(project_id)` returns the thread id for that project, creating
  the entry on first use. The thread id is deterministic
  (`master:<project_id>`), so it can be re-derived; the dict is the source of
  truth for "which conversations exist in this session".
- A `None` / no-project bucket (`master:default`) holds free-form turns typed
  before `/project` is used; it is a normal registry entry.
- The conversation state itself stays in the existing `MemorySaver`
  checkpointer, keyed by that `thread_id`.

### Switching and resuming

- `/project <name>` sets `Cli.active_project` and selects
  `thread_id_for(<name>)` as the active conversation; it also applies the
  0003 project environment context for child processes.
- Every subsequent master-agent turn (`handle_prompt`) and the `/run`
  post-orchestrator summary (`handle_execute`) is sent with that thread id.
- Switching back to a project resumes its conversation where it left off
  (the checkpoint is retained for the session).
- `/project` with no argument continues to report the active project.
- Resetting a project's conversation is `agent.reset(thread_id=...)` for that
  entry; it does not affect other projects' conversations.

### Non-goals (explicit)

- **No persistence across sessions** — the in-memory registry and the
  `MemorySaver` checkpoint are both process-scoped; a new CLI process starts
  with no history. (A SQLite checkpointer is a separate future decision.)
- No change to `MasterAgent.send`'s signature (it already takes `thread_id`).
- No change to the orchestrator: it remains a subprocess per `/run`; only the
  master's own conversation is project-scoped.
- No change to the run registry / observability work (tasks 001–012).

## Why a registry in the main process (not thread id from env only)

- The mapping must survive across turns and correlate all consumers in the
  main process: prompt handling, `/run` summaries, and telemetry. A dict in
  the session is exactly that lifetime.
- The env variable of decision 0003 is for *child* processes; the main process
  is the owner of the session and already holds `Cli.active_project`. It
  should not round-trip its own state through env.
- The registry gives a place to enumerate the session's conversations and to
  reset one project without touching the others.

## Consequences

- Concurrent-in-session prompts against different projects are already
  independent: the checkpointer keeps each thread separate, and the registry
  selects the right one per turn.
- Telemetry `agent_turn` / `agent_reply` records should include the
  `project_id` (or `thread_id`) so turns are attributable in logs.
- `Cli` gains a way to enumerate conversations if useful (`/conversations`);
  optional, not required by this decision.
- Unbounded growth is negligible for one session (one entry per visited
  project); no eviction policy is needed.
