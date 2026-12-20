"""Application entrypoint.

Launches the interactive user CLI and wires free-form user prompts to a
stateful LangGraph conversation with the master agent. ``/run`` and
``/execute`` pause the master conversation, stream the orchestrator agent's
output to the terminal, and resume the conversation when the orchestrator
exits or is interrupted.

Additional command handlers are dependency-injected so the CLI surface stays
constant while the underlying implementations remain swappable:

* ``/<agent> <prompt>`` — direct sub-agent invocation via :mod:`exec_agent`.
* ``/query <task_id | memory> <prompt>`` — read task or memory state.

Active project context (``docs/decisions/0003-project-context-env.md``):
:func:`main` wires the real SQLite ``projects`` registry into the CLI
(``build_cli(project_store=bootstrap_store())``), so ``/project <name>``
validates the project and exports ``AGENTIC_PROJECT_ID`` /
``AGENTIC_PROJECT_ROOT`` / ``AGENTIC_PLAN_ID`` into the CLI process
environment. That environment is snapshotted explicitly by
``cli.orchestrator_runner._prepare_child_run`` (``Popen(..., env=child.env)``)
when ``/run`` spawns the orchestrator, so the child receives the project
context with no signature change to ``run_orchestrator_stream(project,
prompt)``. ``build_cli`` itself does NOT default to a real registry: a
``build_cli(...)`` call with no ``project_store`` leaves ``/project`` with its
legacy accept-anything behaviour and writes no environment variables.

Project conversations (``docs/decisions/0004-project-conversation-registry.md``):
:func:`build_cli` builds EXACTLY ONE in-memory
:class:`cli.conversations.ConversationRegistry` for the session and injects it
into the :class:`cli.cli.Cli` (``Cli(conversations=registry)``). ``handle_prompt``
and the post-orchestrator summary in ``handle_execute`` then send the master
agent's turn with the active project's thread id
(``cli.active_thread_id`` -> ``master:<project_id>``, or ``master:default``
while no project is selected) instead of the single shared ``master`` thread.
The registry is reachable through the ``cli_ref['cli']`` seam, so both handlers
see the same session instance. A ``reset_thread`` hook ties the registry's
per-project reset to ``MasterAgent.reset(thread_id=...)``.
"""

from __future__ import annotations

import inspect
import json
import sys
from pathlib import Path
from typing import Any, Callable, Dict, Optional

_SRC_DIR = Path(__file__).resolve().parent
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from cli.cli import Cli  # noqa: E402
from cli.conversations import (  # noqa: E402
    DEFAULT_THREAD_ID,
    ConversationRegistry,
)
from cli.orchestrator_runner import (  # noqa: E402
    OrchestratorRunResult,
    run_orchestrator_stream,
)
from master_agent import MasterAgent  # noqa: E402

OrchestratorRunner = Callable[[str, str], OrchestratorRunResult]
#: Callable invoked for ``/<agent> <prompt>``: (agent_name, prompt) -> text.
AgentRunner = Callable[[str, str], str]
#: Callable invoked for ``/query <target> <prompt>``: (target, prompt) -> text.
QueryRunner = Callable[[str, str], str]

#: Maps a short CLI agent name to the role file used by :mod:`exec_agent`.
DEFAULT_AGENT_ROLES: Dict[str, str] = {
    "master": "master.agents.md",
    "orchestrator": "orchestrator.agents.md",
    "task_manager": "task_manager.agents.md",
    "memory_manager": "memory_manager.agents.md",
    "worker": "worker.agents.md",
    "reviewer": "reviewer.agents.md",
    "review": "reviewer.agents.md",
    "repo_ingestion": "repo_ingestion.agents.md",
    "task_expounder": "task_expounder.agents.md",
    "task_chunker": "task_chunker.agents.md",
    "task_groomer": "task_groomer.agents.md",
}


def build_summary_prompt(project: str, orchestrator_stdout: str) -> str:
    """Build the master-agent prompt asking for a one-paragraph summary."""
    output = (orchestrator_stdout or "").strip() or "(no output)"
    return (
        f"The orchestrator finished running on project '{project}'.\n\n"
        f"Orchestrator stdout:\n{output}\n\n"
        "Give a brief 1-paragraph summary of the work completed by the "
        "orchestrator based on this output. Do not call tools."
    )


# ----------------------------------------------------------------------
# Thread-scoped master-agent calls (ADR 0004)
# ----------------------------------------------------------------------


def _accepts_thread_id(function: Callable[..., Any]) -> bool:
    """True when ``function`` takes a ``thread_id`` argument."""
    try:
        parameters = inspect.signature(function).parameters
    except (TypeError, ValueError):  # no introspectable signature
        return False
    return "thread_id" in parameters


def _send_master_turn(agent: Any, prompt: str, thread_id: str) -> str:
    """Send one master-agent turn on ``thread_id``.

    A real :class:`MasterAgent` takes the thread-scoped ``send(prompt,
    thread_id=...)`` path, so each project's turns land in that project's
    conversation. A chat-only double (``chat(prompt)`` and nothing else, as the
    orchestrator CLI and project-context fakes are) keeps working through
    ``chat`` instead of raising ``AttributeError``.
    """
    send = getattr(agent, "send", None)
    if callable(send) and _accepts_thread_id(send):
        return send(prompt, thread_id=thread_id)
    return agent.chat(prompt)


def _reset_agent_thread(agent: Any, thread_id: str) -> None:
    """Drop the agent's stored history for ``thread_id`` when it supports it."""
    reset = getattr(agent, "reset", None)
    if callable(reset) and _accepts_thread_id(reset):
        reset(thread_id=thread_id)


def _conversation_thread_id(cli: Optional[Cli]) -> str:
    """The active project's conversation thread id (default bucket if unset)."""
    if cli is None:
        return DEFAULT_THREAD_ID
    return cli.active_thread_id


# ----------------------------------------------------------------------
# Default agent and query handlers
# ----------------------------------------------------------------------


def make_agent_handler(
    *,
    model: Optional[Any] = None,
    roles: Optional[Dict[str, str]] = None,
    run_role_fn: Optional[Callable[..., str]] = None,
    telemetry: Optional[Any] = None,
) -> AgentRunner:
    """Build a ``/<agent> <prompt>`` handler backed by :mod:`exec_agent`."""
    role_map = dict(roles or DEFAULT_AGENT_ROLES)

    def handle_agent(agent: str, prompt: str) -> str:
        if not prompt.strip():
            return f"usage: /{agent} <prompt>"
        role_file = role_map.get(agent.lower())
        if role_file is None:
            return f"unknown agent '{agent}'; known: {', '.join(sorted(role_map))}"
        try:
            if run_role_fn is not None:
                return run_role_fn(role_file, prompt, model=model, telemetry=telemetry)
            from exec_agent import run_role

            return run_role(role_file, prompt, model=model, telemetry=telemetry)
        except Exception as exc:  # noqa: BLE001 - keep the CLI interactive
            return f"agent '{agent}' error: {exc}"

    return handle_agent


def make_query_handler(
    *,
    store: Optional[Any] = None,
    memory_store: Optional[Any] = None,
    project: str = "default",
) -> QueryRunner:
    """Build a ``/query <target> <prompt>`` handler over task and memory stores."""

    def _resolve_stores() -> tuple[Optional[Any], Optional[Any]]:
        resolved_memory = memory_store
        resolved_store = store
        if resolved_memory is None and resolved_store is None:
            from storage.sqlite import SqliteStore

            resolved_store = SqliteStore(":memory:")
        if resolved_memory is None and resolved_store is not None:
            from storage.memory_store import MemoryStore

            resolved_memory = MemoryStore(resolved_store)
        return resolved_store, resolved_memory

    def handle_query(target: str, prompt: str) -> str:
        key = (target or "").strip().lower()
        if not key:
            return "usage: /query <task_id | memory> <prompt>"
        resolved_store, resolved_memory = _resolve_stores()
        try:
            from tools import memory_tools, task_tools

            if key == "memory":
                result = memory_tools.query_memory(
                    resolved_memory,
                    project=project,
                    search=prompt or None,
                )
            else:
                from storage.task_store import PlanStore

                plans = PlanStore(resolved_store)
                result = task_tools.get_plan(plans, key)
                if not result.get("ok") and prompt:
                    tasks = plans.list_tasks(key)
                    matches = [
                        task
                        for task in tasks
                        if prompt.lower() in json.dumps(task, default=str).lower()
                    ]
                    result = {
                        "ok": True,
                        "summary": f"{len(matches)} matching task(s) for '{prompt}'.",
                        "results": matches,
                    }
        except Exception as exc:  # noqa: BLE001 - keep the CLI interactive
            return f"query '{target}' error: {exc}"
        return json.dumps(result, indent=2, default=str)

    return handle_query


def build_cli(
    agent: Optional[Any] = None,
    *,
    output: Optional[Callable[[str], None]] = None,
    run_orchestrator: OrchestratorRunner = run_orchestrator_stream,
    run_agent: Optional[AgentRunner] = None,
    run_query: Optional[QueryRunner] = None,
    model: Optional[Any] = None,
    store: Optional[Any] = None,
    memory_store: Optional[Any] = None,
    telemetry: Optional[Any] = None,
    run_role_fn: Optional[Callable[..., str]] = None,
    project_store: Optional[Any] = None,
) -> Cli:
    """Build a CLI session wired to the master agent and orchestrator runner.

    ``project_store`` optionally wires the ``projects`` registry used by
    ``/project <name>`` to validate the name and export the
    ``AGENTIC_PROJECT_*`` process environment (ADR 0003). It accepts a
    ``ProjectRepository`` or a ``SqliteStore``-like (wrapped lazily). When
    omitted, no registry is wired and ``/project`` keeps its legacy behaviour.
    """
    if telemetry is None:
        from pipelines.base import resolve_telemetry

        telemetry = resolve_telemetry(
            default_agent="master",
            default_stream="master",
        )
    if agent is None:
        agent = MasterAgent(telemetry=telemetry)
    emit = output or print
    cli_ref: dict[str, Cli] = {}

    def handle_prompt(prompt: str) -> str:
        if not prompt.strip():
            return ""
        cli = cli_ref.get("cli")
        project = getattr(cli, "active_project", None)
        thread_id = _conversation_thread_id(cli)
        telemetry.log(
            "cli_prompt",
            agent="master",
            stream="master",
            entrypoint="main",
            project=project,
            thread_id=thread_id,
            prompt=prompt[:2000],
        )
        try:
            return _send_master_turn(agent, prompt, thread_id)
        except KeyboardInterrupt:
            raise
        except Exception as exc:  # noqa: BLE001 - keep the CLI interactive
            telemetry.log(
                "cli_error",
                agent="master",
                stream="master",
                entrypoint="main",
                project=project,
                level="error",
                error=str(exc),
            )
            return f"master agent error: {exc}"

    def handle_execute(prompt: str) -> str:
        cli = cli_ref.get("cli")
        project = getattr(cli, "active_project", None)
        if not project:
            return "no active project; use /project <name> first"
        # The AGENTIC_PROJECT_* environment exported by /project is inherited
        # by the orchestrator child: orchestrator_runner._prepare_child_run
        # snapshots os.environ and passes it explicitly as Popen(env=...), so
        # the pinned (project, prompt) runner signature needs no change.

        telemetry.log(
            "cli_execute",
            agent="orchestrator",
            stream="orchestrator",
            entrypoint="main",
            project=project,
            prompt=prompt[:2000],
        )
        try:
            result = run_orchestrator(project, prompt)
        except KeyboardInterrupt:
            return ""
        except Exception as exc:  # noqa: BLE001 - keep the CLI interactive
            telemetry.log(
                "cli_error",
                agent="orchestrator",
                stream="orchestrator",
                entrypoint="main",
                project=project,
                level="error",
                error=str(exc),
            )
            return f"orchestrator error: {exc}"

        if result.interrupted:
            return ""
        if result.returncode != 0:
            telemetry.log(
                "cli_error",
                agent="orchestrator",
                stream="orchestrator",
                entrypoint="main",
                project=project,
                level="error",
                error=f"orchestrator exited with code {result.returncode}",
            )
            return f"orchestrator exited with code {result.returncode}"

        # The summary is recorded in the active project's conversation, not in
        # a shared history, so a later switch back resumes this project's thread.
        thread_id = _conversation_thread_id(cli)
        try:
            return _send_master_turn(
                agent, build_summary_prompt(project, result.output), thread_id
            )
        except Exception as exc:  # noqa: BLE001 - keep the CLI interactive
            return f"master agent error: {exc}"

    resolved_agent_handler = run_agent or make_agent_handler(
        model=model,
        run_role_fn=run_role_fn,
        telemetry=telemetry,
    )
    resolved_query_handler = run_query or make_query_handler(
        store=store, memory_store=memory_store
    )

    project_repository: Optional[Any] = None
    if project_store is not None:
        from storage.projects import ProjectRepository

        if isinstance(project_store, ProjectRepository):
            project_repository = project_store
        else:
            project_repository = ProjectRepository(project_store)

    # One registry for the whole session (ADR 0004). ``handle_prompt`` and
    # ``handle_execute`` reach the same instance through the ``cli_ref['cli']``
    # seam, and the registry's ``reset_thread`` hook clears the matching
    # master-agent checkpoint so a per-project reset drops that project's
    # history and nothing else.
    conversations = ConversationRegistry(
        reset_thread=lambda thread_id: _reset_agent_thread(agent, thread_id)
    )
    cli = Cli(
        on_prompt=handle_prompt,
        on_agent=resolved_agent_handler,
        on_query=resolved_query_handler,
        on_execute=handle_execute,
        output=emit,
        project_repository=project_repository,
        conversations=conversations,
    )
    cli_ref["cli"] = cli
    return cli


def main() -> int:
    """Launch the interactive CLI with the real SQLite project registry wired."""
    from pipelines.base import resolve_telemetry
    from storage.sqlite import bootstrap_store

    telemetry = resolve_telemetry(default_agent="master", default_stream="master")
    try:
        return build_cli(project_store=bootstrap_store(), telemetry=telemetry).run()
    finally:
        shutdown = getattr(telemetry, "shutdown", None)
        if callable(shutdown):
            shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
