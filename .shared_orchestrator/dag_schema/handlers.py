"""Built-in verb handlers for the YAML DAG runtime.

Each function in this module implements one of the verbs declared in
:mod:`dag_schema.verbs`.  They all share the uniform handler signature
``handler(invocation: NodeInvocation) -> NodeResult``.

Handlers are intentionally *thin adapters*: they read their arguments and the
resolved :class:`~dag_schema.context.NodeContext`, call into the orchestrator
services injected via ``invocation.services`` (memory subsystem, plan store,
workspace manager, telemetry, ...) and return a :class:`NodeResult`.

When a required service is not injected the handler degrades gracefully and
records a log line instead of raising, so a pipeline can be validated and
dry-run without a live LLM or database.

Service keys understood by the handlers
---------------------------------------
``llm``            callable ``(messages, role, args) -> str`` used by ``llm_prompt``
``memory``         object with ``retrieve_for_task(task_spec, project=..., top_k=..., min_similarity=...)``
``memory_formatter`` callable ``(memories) -> str`` (defaults to a simple renderer)
``store``          object with ``execute(statement, params)`` / ``query(...)``
``workspace``      object with ``edit(invocation, prompt=...)`` / ``diff(invocation)``
                   and optional ``commit(invocation, message=...)``
``reviewer``       callable ``(invocation, prompt=...) -> NodeResult`` for ``review``
``interrupt``      callable ``(payload) -> Any`` used by ``human_review``
``skills``         callable ``(task_spec, skills_dir=...) -> list`` for ``skill_lookup``
``telemetry``      object with ``log_orchestrator``/``log_worker``
``context_blobs``  mapping of blob name -> payload, resolved by ``blob:`` context
                   entries (see :mod:`dag_schema.context`)
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Tuple

from .contract import NodeInvocation, NodeResult
from .prompts import render_prompt

#: Verb name -> handler function.
BUILTIN_HANDLERS: Dict[str, Any] = {}


def _log(invocation: NodeInvocation, message: str) -> None:
    """Emit a log line to telemetry when available (best effort)."""
    telemetry = invocation.service("telemetry")
    if telemetry is not None and hasattr(telemetry, "log_orchestrator"):
        try:
            telemetry.log_orchestrator(message)
        except Exception:  # noqa: BLE001 - telemetry must never break execution
            pass


def _resolve_plan_project(invocation: NodeInvocation) -> str:
    """Resolve the active plan's project name from the injected plan store.

    Memory curation and retrieval must agree on the project scope even when the
    graph state does not carry an explicit ``project`` key.  The plan record is
    the authoritative source of the project name.
    """
    plan_store = invocation.service("plan_store")
    if plan_store is None:
        return ""
    plan_id = invocation.arg("plan_id") or invocation.state_value("plan_id")
    if not plan_id:
        return ""
    try:
        plan = plan_store.get_plan(str(plan_id))
    except Exception:  # noqa: BLE001 - project resolution is best effort
        return ""
    if not plan:
        return ""
    return str(plan.get("project") or "").strip()


def _resolve_project(invocation: NodeInvocation) -> str:
    """Resolve the project scope for memory curation and retrieval.

    Prefer an explicit argument/state value, then the active plan's project,
    and finally the workspace repository name.  Keeping this resolution in one
    helper ensures curation and retrieval always use the same scope.
    """
    explicit = (
        invocation.arg("project")
        or invocation.state_value("project")
        or invocation.state_value("selected_project")
    )
    if explicit:
        return str(explicit)
    plan_project = _resolve_plan_project(invocation)
    if plan_project:
        return plan_project
    workspace_manager = invocation.service("workspace_manager")
    repo_root = getattr(workspace_manager, "repo_root", None)
    if repo_root is not None:
        name = getattr(repo_root, "name", "")
        if name:
            return str(name)
    return "default"


def _format_memories(memories: List[Dict[str, Any]]) -> str:
    """Render retrieved memories into a prompt block.

    Delegates to :func:`memory.format_memories_for_prompt` so the orchestrator
    has exactly one memory rendering format (the same block the planner injects
    into ``state["memory_context"]``).
    """
    if not memories:
        return ""
    try:
        from memory import format_memories_for_prompt
    except ImportError:  # pragma: no cover - dag_schema used standalone
        format_memories_for_prompt = None
    if format_memories_for_prompt is not None:
        return format_memories_for_prompt(memories)
    lines = ["ORCHESTRATOR-INJECTED PROJECT MEMORIES (Read-Only Context):"]
    for idx, mem in enumerate(memories, start=1):
        category = str(mem.get("category", "discovery")).upper()
        summary = str(mem.get("summary") or mem.get("content") or "").strip()
        lines.append(f"{idx}. [{category}] {summary}")
    return "\n".join(lines)


def _state_slices(invocation: NodeInvocation) -> Dict[str, Any]:
    """Return the ``args.state_inputs`` slices read from the runtime state.

    ``state_inputs`` is a list of state keys (or ``{"label": "state_key"}``
    mappings) that a generic node wants rendered into its prompt.  This is how
    a generic verb ingests arbitrary runtime data without a bespoke handler.
    """
    raw = invocation.arg("state_inputs") or ()
    if isinstance(raw, str):
        raw = (raw,)
    slices: Dict[str, Any] = {}
    for item in raw:
        if isinstance(item, Mapping):
            for label, key in item.items():
                value = invocation.state_value(str(key))
                if value not in (None, "", [], {}):
                    slices[str(label)] = value
        else:
            key = str(item)
            value = invocation.state_value(key)
            if value not in (None, "", [], {}):
                slices[key] = value
    return slices


def _render_prompt(invocation: NodeInvocation) -> str:
    """Build the prompt text from the node's context bundle, args and state."""
    return render_prompt(
        invocation.context,
        template=invocation.arg("prompt_template"),
        state_slices=_state_slices(invocation),
    )


def handle_llm_prompt(invocation: NodeInvocation) -> NodeResult:
    """Render a prompt (role + injected context) and call an LLM.

    Inputs: ``current_task``, ``memory_context``, ``feedback`` (via context).
    Outputs: ``logs`` plus ``args.output_state_key`` when set.

    The prompt is assembled generically from the node's ``context:`` bundle
    (``file`` / ``text`` / ``state_key`` / ``blob`` entries), the optional
    ``prompt_template`` and any ``state_inputs`` slices.  This is what lets one
    verb stand in for several legacy node-specific prompt builders.

    ``args.curate_memories: true`` turns the verb into the memory-curation
    node: the ``[MEMORY]`` candidates in ``args.source_state_key`` (default
    ``validation_output``) are reconciled against the memory store through the
    ``memory_agent`` service.  That is the generic replacement for the deleted
    ``memory_agent_node_exec`` helper.
    """
    role = invocation.arg("role")
    prompt = _render_prompt(invocation)
    llm = invocation.service("llm")
    logs: List[str] = [f"[llm_prompt:{invocation.node_id}] role={role!r}"]

    if llm is None:
        logs.append(
            f"[llm_prompt:{invocation.node_id}] no 'llm' service injected; "
            "prompt rendered but not sent"
        )
        response = ""
    else:
        messages = [("system", prompt)] if prompt else []
        response = str(
            llm(
                messages,
                role=role,
                args=dict(invocation.args),
            )
        )
        logs.append(f"[llm_prompt:{invocation.node_id}] response: {response[:200]}")

    update: Dict[str, Any] = {}
    output_key = invocation.arg("output_state_key")
    if output_key:
        update[str(output_key)] = response

    if invocation.arg("curate_memories", False):
        curation_logs = _curate_memories(invocation, response)
        if curation_logs:
            update["logs"] = list(invocation.state.get("logs") or []) + curation_logs
            logs.extend(curation_logs)

    _log(invocation, logs[-1])
    return NodeResult(update=update, logs=tuple(logs))


def _curate_memories(invocation: NodeInvocation, llm_response: str) -> List[str]:
    """Reconcile ``[MEMORY]`` candidates from the node's source state key.

    Returns the log lines to append (empty when there is nothing to curate or
    no ``memory_agent`` service was injected).
    """
    agent = invocation.service("memory_agent")
    if agent is None:
        return []
    source_key = str(invocation.arg("source_state_key", "validation_output"))
    log_text = str(invocation.state_value(source_key, "") or "")
    if not log_text:
        return []

    project = _resolve_project(invocation)
    task_id = invocation.state_value("current_task_id") or None
    attempt = invocation.state_value("attempt_count")

    decision_fn = None
    if llm_response.strip() and hasattr(agent, "parse_decision"):
        from memory import parse_structured_memories_from_logs

        candidates = parse_structured_memories_from_logs(log_text)
        if candidates:
            parsed = agent.parse_decision(llm_response, candidates[0], [])
            if parsed is not None:
                decision_fn = lambda cand, neighbors, prompt: parsed  # noqa: E731

    results = agent.curate_logs(
        log_text,
        project=project,
        task_id=task_id,
        attempt=attempt,
        log_stream="worker.log",
        source_type="worker_log",
        telemetry=invocation.service("telemetry"),
        decision_fn=decision_fn,
    )
    if not results:
        return []
    summary = ", ".join(f"{r.action}:{r.memory_id}(v{r.version})" for r in results)
    return [f"[Memory Agent] Processed {len(results)} discovery item(s): {summary}"]


def handle_memory_lookup(invocation: NodeInvocation) -> NodeResult:
    """Retrieve relevant memories for the current task into state.

    Inputs: ``current_task``.
    Outputs: ``retrieved_memories`` and ``args.output_state_key`` (default
    ``memory_context``).
    """
    task_spec = invocation.state_value("current_task") or {}
    output_key = str(invocation.arg("output_state_key", "memory_context"))
    memory = invocation.service("memory")
    logs: List[str] = [f"[memory_lookup:{invocation.node_id}]"]

    if memory is None:
        logs.append("no 'memory' service injected; skipping retrieval")
        return NodeResult(update={"retrieved_memories": [], output_key: ""}, logs=tuple(logs))

    project = _resolve_project(invocation)
    memories = memory.retrieve_for_task(
        task_spec,
        project=str(project),
        top_k=int(invocation.arg("top_k", 5)),
        min_similarity=float(invocation.arg("min_similarity", 0.75)),
    )
    formatter = invocation.service("memory_formatter") or _format_memories
    rendered = formatter(memories)
    logs.append(f"retrieved {len(memories)} memory item(s)")
    _log(invocation, logs[-1])
    return NodeResult(
        update={"retrieved_memories": list(memories), output_key: rendered},
        logs=tuple(logs),
    )


def handle_sql_query(invocation: NodeInvocation) -> NodeResult:
    """Execute a SQL statement against the orchestrator SQLite store.

    Inputs: none (statement + params come from ``args``).
    Outputs: ``logs`` plus ``args.output_state_key`` when set.
    """
    statement = str(invocation.arg("statement", ""))
    params = tuple(invocation.arg("params", ()) or ())
    mode = str(invocation.arg("mode", "read"))
    store = invocation.service("store")
    logs: List[str] = [f"[sql_query:{invocation.node_id}] mode={mode}"]

    if store is None:
        logs.append("no 'store' service injected; statement not executed")
        return NodeResult(logs=tuple(logs))

    if mode == "write":
        result = store.execute(statement, params)
    else:
        result = store.query(statement, params)

    update: Dict[str, Any] = {}
    output_key = invocation.arg("output_state_key")
    if output_key:
        update[str(output_key)] = result
    logs.append(f"statement executed ({mode})")
    _log(invocation, logs[-1])
    return NodeResult(update=update, logs=tuple(logs))


def handle_workspace_edit(invocation: NodeInvocation) -> NodeResult:
    """Provision/mutate/commit an ephemeral git worktree.

    Inputs: ``current_task_id``, ``current_task``, ``workspace_path``,
    ``feedback``.
    Outputs: ``diff``, ``validation_output``, ``attempt_count``.

    The prompt handed to the workspace service is rendered generically from the
    node's ``context:`` bundle (role prompt, ``AGENTS.md``, memory, feedback,
    extra blobs) plus ``args.prompt_template`` / ``args.state_inputs``.  The
    service receives it as ``invocation.services["prompt"]`` so a single
    ``workspace_edit`` verb can drive any code-writing agent.
    """
    task_id = invocation.state_value("current_task_id", "")
    logs: List[str] = [f"[workspace_edit:{invocation.node_id}] task={task_id!r}"]
    if not task_id:
        logs.append("no active task; nothing to edit")
        return NodeResult(logs=tuple(logs))

    workspace = invocation.service("workspace")
    if workspace is None:
        logs.append("no 'workspace' service injected; skipping edit")
        return NodeResult(logs=tuple(logs))

    attempts = int(invocation.state_value("attempt_count", 0)) + 1
    prompt = _render_prompt(invocation)
    validation_runner = invocation.arg("validation_runner")
    if validation_runner is not None:
        validation_output = str(validation_runner(invocation))
    else:
        validation_output = str(workspace.edit(invocation, prompt=prompt) or "")

    diff = str(workspace.diff(invocation) or "")
    commit_message = invocation.arg("commit_message")
    if commit_message and hasattr(workspace, "commit"):
        try:
            workspace.commit(invocation, message=str(commit_message))
        except Exception as exc:  # noqa: BLE001 - commit is best effort
            logs.append(f"commit skipped: {exc}")
    logs.append(f"attempt {attempts} complete; diff length={len(diff)}")
    _log(invocation, logs[-1])
    return NodeResult(
        update={
            "attempt_count": attempts,
            "diff": diff,
            "validation_output": validation_output,
        },
        logs=tuple(logs),
    )


def handle_review(invocation: NodeInvocation) -> NodeResult:
    """Inspect diff + validation output and decide APPROVED/REJECTED/BLOCKED.

    Inputs: ``diff``, ``validation_output``, ``attempt_count``.
    Outputs: ``review_status``, ``feedback``, ``attempt_count``.

    The reviewer prompt is rendered generically from the node's ``context:``
    bundle (reviewer role prompt, diff, validation output, task brief, extra
    blobs) and passed to the ``reviewer`` service as
    ``invocation.services["prompt"]``.  When no reviewer service is injected a
    deterministic gate decides the outcome.
    """
    prompt = _render_prompt(invocation)
    reviewer = invocation.service("reviewer")
    if reviewer is not None:
        result = reviewer(invocation, prompt=prompt)
        if isinstance(result, NodeResult):
            return result
        if isinstance(result, Mapping):
            return NodeResult(update=dict(result))
        raise TypeError(
            f"reviewer service returned {type(result).__name__}; expected NodeResult or mapping"
        )

    # Deterministic fallback: no diff or failing validation output => REJECTED.
    diff = str(invocation.state_value("diff", "") or "")
    validation_output = str(invocation.state_value("validation_output", "") or "")
    attempts = int(invocation.state_value("attempt_count", 1) or 1)
    max_attempts = int(invocation.arg("max_attempts", 3))
    on_blocked = str(invocation.arg("on_blocked", "preserve_branch"))
    logs: List[str] = [f"[review:{invocation.node_id}] attempt {attempts}/{max_attempts}"]

    if not diff:
        status, feedback = "REJECTED", "No git diff or code modifications were produced."
    elif "FAILED" in validation_output.upper() or "ERROR" in validation_output.upper():
        status, feedback = "REJECTED", validation_output.strip()
    else:
        status, feedback = "APPROVED", ""

    if status == "REJECTED" and attempts >= max_attempts:
        status = "BLOCKED"
        feedback = (
            f"Circuit breaker tripped after {attempts} attempts "
            f"(on_blocked={on_blocked}).\n{feedback}"
        )

    logs.append(f"decision={status}")
    _log(invocation, logs[-1])
    return NodeResult(
        update={"review_status": status, "feedback": feedback},
        logs=tuple(logs),
    )


def handle_route(invocation: NodeInvocation) -> NodeResult:
    """Pure routing node: no side effects.

    Inputs: none.  Outputs: none.  Routing is performed by the conditional
    transitions attached to this node.
    """
    return NodeResult(logs=(f"[route:{invocation.node_id}]",))


def handle_human_review(invocation: NodeInvocation) -> NodeResult:
    """Human-in-the-loop interrupt that pauses for a decision.

    Inputs: ``args.report_state_key`` (default ``grooming_report``).
    Outputs: ``args.approve_state_key`` (default ``groomer_approved``) and
    ``groomer_feedback``.
    """
    report_key = str(invocation.arg("report_state_key", "grooming_report"))
    approve_key = str(invocation.arg("approve_state_key", "groomer_approved"))
    report = invocation.state_value(report_key, "Backlog grooming complete.")
    interrupt = invocation.service("interrupt")

    if interrupt is None:
        # Non-interactive default: auto-approve so the pipeline can run headless.
        return NodeResult(
            update={approve_key: True, "groomer_feedback": ""},
            logs=(f"[human_review:{invocation.node_id}] auto-approved (non-interactive)",),
        )

    # Human-wait segment span: captures how long the graph blocked at this
    # interrupt waiting for the human decision.
    try:
        from observability import start_span as _start_span
    except Exception:  # noqa: BLE001
        _start_span = None  # type: ignore[assignment]

    import contextlib as _contextlib

    _wait_ctx = (
        _start_span(
            "human.wait",
            attributes={
                "agent.conversation_id": invocation.state_value("conversation_id"),
                "agent.thread_id": invocation.state_value("thread_id"),
                "human.wait.kind": "human_review_interrupt",
                "human_review.node_id": invocation.node_id,
            },
        )
        if _start_span is not None
        else _contextlib.nullcontext(None)
    )
    with _wait_ctx:
        response = interrupt(report)
    text = str(response).strip()
    approved = text.lower() in ("", "accept", "yes", "y", "ok", "proceed", "1")
    return NodeResult(
        update={approve_key: approved, "groomer_feedback": "" if approved else text},
        logs=(f"[human_review:{invocation.node_id}] approved={approved}",),
    )


def handle_skill_lookup(invocation: NodeInvocation) -> NodeResult:
    """Infer curated skills for the current task into state.

    Inputs: ``current_task``.
    Outputs: ``args.output_state_key`` (default ``suggested_skills``).
    """
    task_spec = invocation.state_value("current_task") or {}
    output_key = str(invocation.arg("output_state_key", "suggested_skills"))
    skills_fn = invocation.service("skills")
    logs: List[str] = [f"[skill_lookup:{invocation.node_id}]"]

    if skills_fn is None:
        logs.append("no 'skills' service injected; skipping inference")
        return NodeResult(update={output_key: []}, logs=tuple(logs))

    suggestions = skills_fn(task_spec, skills_dir=invocation.arg("skills_dir"))
    skill_ids = [
        getattr(s, "skill_id", None) or (s.get("skill_id") if isinstance(s, Mapping) else str(s))
        for s in suggestions
    ]
    logs.append(f"inferred {len(skill_ids)} skill(s)")
    _log(invocation, logs[-1])
    return NodeResult(update={output_key: skill_ids}, logs=tuple(logs))


def builtin_handlers() -> Dict[str, Any]:
    """Return a fresh mapping of verb name -> built-in handler."""
    return {
        "llm_prompt": handle_llm_prompt,
        "memory_lookup": handle_memory_lookup,
        "sql_query": handle_sql_query,
        "workspace_edit": handle_workspace_edit,
        "review": handle_review,
        "route": handle_route,
        "human_review": handle_human_review,
        "skill_lookup": handle_skill_lookup,
    }


BUILTIN_HANDLERS = builtin_handlers()


__all__ = [
    "BUILTIN_HANDLERS",
    "builtin_handlers",
    "handle_human_review",
    "handle_llm_prompt",
    "handle_memory_lookup",
    "handle_review",
    "handle_route",
    "handle_skill_lookup",
    "handle_sql_query",
    "handle_workspace_edit",
]
