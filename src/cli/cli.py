"""Interactive CLI layer for the agentic orchestrator.

Implements the command surface described in ``docs/SPEC.md`` using
``prompt_toolkit`` for multiline input and interactive line editing.

Supported command forms::

    /<agent> <prompt>                # send a prompt directly to a sub-agent
    /project <# | name>              # switch the active project
    /query <task_id | memory> <prompt>
    /execute | /run                  # start work on the current project
    /exit | /die                     # quit the CLI

Plain text without a leading ``/`` is treated as a human prompt for the
master agent. For now all handlers default to echoing the prompt back; real
handlers (for example a stateful master-agent conversation) can be injected
into :class:`Cli`.

Besides the interactive slash-command loop this module owns the ``run-board``
subcommand parser and dispatcher selected by
``docs/decisions/0002-run-board-ui.md`` section 1::

    agentic run-board [--db PATH] [--refresh-interval SECONDS]
                      [--stale-after SECONDS] [--once]

The parser is built by :func:`build_arg_parser` (never at import time) and
:func:`main` dispatches ``run-board`` to
``ui.run_board.run_run_board(db_path=..., refresh_interval=..., stale_after=...,
once=...)``. The slash-command surface above is unchanged: no slash command is
registered for the board.

Active project context (``docs/decisions/0003-project-context-env.md``)
-----------------------------------------------------------------------
``/project <name>`` is the session owner's project switch. The exact rule
(orchestrator ruling R1), relied on by the project-to-conversation registry:

* **With a ``project_repository`` wired** (``build_cli(project_store=...)``,
  which ``src/main.py::main()`` wires to the real SQLite registry): the name is
  resolved through the registry. An unknown name returns an error string listing
  the valid project ids and leaves BOTH ``Cli.active_project`` and the process
  environment untouched. A known name sets ``Cli.active_project`` to the
  resolved project id, exports ``AGENTIC_PROJECT_ID`` /
  ``AGENTIC_PROJECT_ROOT`` (``projects.path``) / ``AGENTIC_PLAN_ID``
  (``projects.plan_id``) into ``os.environ`` through
  :func:`runtime.project_context.export_project_context` (the single writer of
  those variables), and returns EXACTLY ``"active project: <resolved id>"``.
* **Without a registry wired** (a bare ``Cli()`` or a ``build_cli`` call with no
  ``project_store``): behaviour is unchanged — the name is accepted verbatim,
  ``Cli.active_project`` is set, ``active project: <name>`` is returned, and NO
  validation or environment write happens.

``/project`` with no selector always returns ``active project: <current|none>``.

Project conversations (``docs/decisions/0004-project-conversation-registry.md``)
--------------------------------------------------------------------------------
The CLI session carries an in-memory
:class:`cli.conversations.ConversationRegistry` (:attr:`Cli.conversations`):
``build_cli`` injects one shared instance for the whole session, while a bare
``Cli()`` creates its own private one.

* ``/project <name>`` also selects that project's conversation thread
  (``master:<name>``) and switches the active conversation to it. The switch is
  reported on the CLI output stream (``conversation: master:<name> (resumed)``
  or ``(new)``) so the command's own result string stays byte-identical.
* :attr:`Cli.active_thread_id` is the thread id of the active conversation —
  ``master:default`` while no project is selected — and is what the master
  agent's turns and ``/run`` summaries are sent with.
* :meth:`Cli.reset_conversation` drops one project's conversation.
* Enumerating and resetting conversations is API, not CLI surface: no slash
  command is registered for it (ADR 0004 makes ``/conversations`` optional).
"""

from __future__ import annotations

import argparse
import math
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Callable, Literal, Optional

from prompt_toolkit import PromptSession
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.key_binding import KeyBindings

from cli.conversations import ConversationRegistry
from runtime.project_context import (
    ProjectContext,
    export_project_context,
)

CommandKind = Literal["agent", "project", "query", "execute", "exit", "prompt"]

EXIT_NAMES = frozenset({"exit", "die"})
EXECUTE_NAMES = frozenset({"execute", "run"})
RESERVED_NAMES = EXIT_NAMES | EXECUTE_NAMES | frozenset({"project", "query"})

PROMPT_MESSAGE = "agentic> "
CONTINUATION_MESSAGE = "    ... "


@dataclass(frozen=True)
class Command:
    """A parsed CLI input line.

    Attributes:
        kind: The command category (``prompt`` for free-form master-agent input).
        target: The agent name, project selector, or query target, when relevant.
        prompt: The remaining prompt text, stripped of the command prefix.
        raw: The original, unparsed input line.
    """

    kind: CommandKind
    target: Optional[str] = None
    prompt: str = ""
    raw: str = ""


def parse_command(raw: str) -> Command:
    """Parse a single CLI input into a :class:`Command`.

    Unrecognized leading commands are treated as ``/<agent> <prompt>`` because
    the spec reserves that form for direct sub-agent invocation.
    """
    text = raw.strip()
    if not text:
        return Command(kind="prompt", prompt="", raw=raw)

    if not text.startswith("/"):
        return Command(kind="prompt", prompt=text, raw=raw)

    head, _, rest = text[1:].partition(" ")
    name = head.strip().lower()
    rest = rest.strip()

    if name in EXIT_NAMES:
        return Command(kind="exit", raw=raw)
    if name in EXECUTE_NAMES:
        return Command(kind="execute", prompt=rest, raw=raw)
    if name == "project":
        return Command(kind="project", target=rest or None, raw=raw)
    if name == "query":
        target, _, query = rest.partition(" ")
        return Command(kind="query", target=target.strip() or None, prompt=query.strip(), raw=raw)

    return Command(kind="agent", target=name, prompt=rest, raw=raw)


@dataclass(frozen=True)
class CliResult:
    """Outcome of handling a single CLI input."""

    output: str = ""
    should_exit: bool = False


PromptHandler = Callable[[str], str]
AgentHandler = Callable[[str, str], str]
QueryHandler = Callable[[str, str], str]
ExecuteHandler = Callable[[str], str]


def echo_prompt(prompt: str) -> str:
    """Default master-agent handler: echo the user prompt back verbatim."""
    return f"echo: {prompt}" if prompt else "echo:"


class Cli:
    """Stateful interactive CLI session.

    The CLI owns local session state such as the active project and the
    prompt-toolkit session. All non-local behaviour is delegated to handler
    callables so the master agent can be wired in later without changing the
    command surface.
    """

    def __init__(
        self,
        *,
        on_prompt: Optional[PromptHandler] = None,
        on_agent: Optional[AgentHandler] = None,
        on_query: Optional[QueryHandler] = None,
        on_execute: Optional[ExecuteHandler] = None,
        output: Callable[[str], None] = print,
        active_project: Optional[str] = None,
        project_repository: Optional[object] = None,
        conversations: Optional[ConversationRegistry] = None,
    ) -> None:
        self.active_project: Optional[str] = active_project
        # Session-lifetime project -> conversation thread id map (ADR 0004).
        # ``build_cli`` injects one shared registry for the whole session; a
        # bare ``Cli()`` gets its own private one so it still works standalone.
        self._conversations = (
            conversations if conversations is not None else ConversationRegistry()
        )
        # Optional ``projects`` registry (``storage.projects.ProjectRepository``
        # or any object with ``get_project``/``list_projects``). When wired,
        # ``/project <name>`` validates the name and exports AGENTIC_PROJECT_*;
        # when ``None`` the CLI keeps its legacy accept-anything behaviour.
        self._project_repository = project_repository
        self._output = output
        self._on_prompt: PromptHandler = on_prompt or echo_prompt
        self._on_agent: AgentHandler = on_agent or self._default_agent
        self._on_query: QueryHandler = on_query or self._default_query
        self._on_execute: ExecuteHandler = on_execute or self._default_execute

    # -- project conversations (ADR 0004) ---------------------------------

    @property
    def conversations(self) -> ConversationRegistry:
        """The session's project-to-conversation registry."""
        return self._conversations

    @property
    def active_thread_id(self) -> str:
        """Thread id of the active conversation (``master:default`` if none).

        Derives the id from ``active_project`` through the registry, so a
        project's conversation exists in the session as soon as the CLI reports
        it as active and the next master-agent turn uses the same thread.
        """
        return self._conversations.thread_id_for(self.active_project)

    def reset_conversation(self, project_id: Optional[str] = None) -> Optional[str]:
        """Drop one project's conversation (``None`` = the no-project bucket).

        Only that project's conversation is dropped: every other project keeps
        its thread and its history. Returns the dropped thread id, or ``None``
        when the project had no conversation in this session.
        """
        return self._conversations.reset(project_id)

    # -- default handlers -------------------------------------------------

    @staticmethod
    def _default_agent(agent: str, prompt: str) -> str:
        return f"echo [{agent}]: {prompt}" if prompt else f"echo [{agent}]:"

    @staticmethod
    def _default_query(target: str, prompt: str) -> str:
        return f"echo [query:{target}]: {prompt}" if prompt else f"echo [query:{target}]:"

    def _default_execute(self, prompt: str) -> str:
        project = self.active_project or "<no active project>"
        detail = f" {prompt}" if prompt else ""
        return f"echo [execute:{project}]:{detail}"

    # -- command dispatch -------------------------------------------------

    def handle_input(self, raw: str) -> CliResult:
        """Parse and dispatch a single CLI input, returning the output text."""
        command = parse_command(raw)

        if command.kind == "exit":
            return CliResult(output="bye", should_exit=True)

        if command.kind == "project":
            return CliResult(output=self._handle_project(command))

        if command.kind == "execute":
            return CliResult(output=self._on_execute(command.prompt))

        if command.kind == "query":
            target = command.target or ""
            return CliResult(output=self._on_query(target, command.prompt))

        if command.kind == "agent":
            assert command.target is not None  # guaranteed by parse_command
            return CliResult(output=self._on_agent(command.target, command.prompt))

        return CliResult(output=self._on_prompt(command.prompt))

    def _handle_project(self, command: Command) -> str:
        """Handle ``/project [<name>]``; see the module docstring for the rule."""
        selector = command.target
        if not selector:
            current = self.active_project or "<none>"
            return f"active project: {current}"
        repository = self._project_repository
        if repository is None:
            # No registry wired: legacy behaviour, no validation and no
            # environment write so no AGENTIC_PROJECT_ID leaks from a test CLI.
            # The conversation switch still happens (ADR 0004).
            self.active_project = selector
            self._switch_conversation(selector)
            return f"active project: {selector}"
        record = repository.get_project(selector)  # type: ignore[attr-defined]
        if record is None:
            valid = sorted(
                str(row["id"])
                for row in repository.list_projects()  # type: ignore[attr-defined]
                if row.get("id")
            )
            valid_text = ", ".join(valid) if valid else "(none registered)"
            return (
                f"unknown project '{selector}'; valid project ids: {valid_text}"
            )
        resolved_id = str(record.get("id") or selector)
        root = str(record.get("path") or "").strip() or None
        plan_id = str(record.get("plan_id") or "").strip() or None
        self.active_project = resolved_id
        export_project_context(
            ProjectContext(project_id=resolved_id, root=root, plan_id=plan_id)
        )
        self._switch_conversation(resolved_id)
        return f"active project: {resolved_id}"

    def _switch_conversation(self, project_id: Optional[str]) -> str:
        """Select ``project_id``'s conversation thread and report the switch.

        The command's own output is a frozen contract (``active project:
        <id>``), so the resume notice is emitted on the CLI output stream
        instead of being appended to the returned string. Switching back to a
        project whose conversation already exists in this session resumes that
        thread, which is what the notice reports.
        """
        resumed = self._conversations.conversation(project_id) is not None
        thread_id = self._conversations.thread_id_for(project_id)
        state = "resumed" if resumed else "new"
        self._output(f"conversation: {thread_id} ({state})")
        return thread_id

    # -- input loop -------------------------------------------------------

    def build_session(self) -> PromptSession[str]:
        """Create a prompt-toolkit session with multiline editing bindings.

        Press Enter to submit, or Alt+Enter (Esc followed by Enter) to insert
        a newline for multiline prompts.
        """
        bindings = KeyBindings()

        @bindings.add("enter")
        def _submit(event) -> None:  # type: ignore[no-untyped-def]
            event.current_buffer.validate_and_handle()

        @bindings.add("escape", "enter")
        def _insert_newline(event) -> None:  # type: ignore[no-untyped-def]
            event.current_buffer.insert_text("\n")

        return PromptSession(
            history=InMemoryHistory(),
            multiline=True,
            prompt_continuation=lambda width, line_number, is_soft_wrap: CONTINUATION_MESSAGE,
            key_bindings=bindings,
        )

    def run(self) -> int:
        """Run the interactive loop until exit is requested or input ends."""
        session = self.build_session()
        self._output("Type a prompt or use /<agent>, /project, /query, /execute, /exit.")

        while True:
            try:
                raw = session.prompt(PROMPT_MESSAGE)
            except KeyboardInterrupt:
                continue
            except EOFError:
                break

            try:
                result = self.handle_input(raw)
            except KeyboardInterrupt:
                # An interrupt during a long-running command (for example a
                # streamed /run) resumes the interactive conversation.
                self._output("")
                continue
            if result.output:
                self._output(result.output)
            if result.should_exit:
                break

        return 0


def run_cli(cli: Optional[Cli] = None) -> int:
    """Convenience entrypoint that runs a :class:`Cli` instance."""
    return (cli or Cli()).run()


# -- run-board subcommand (ADR 0002 section 1) --------------------------

#: The subcommand token that dispatches to the read-only run board panel.
RUN_BOARD_COMMAND = "run-board"


def _positive_seconds(text_value: str) -> float:
    """argparse type for ``--refresh-interval``: a positive number of seconds.

    A non-positive value is a usage error (ADR 0002 section 1), so argparse
    rejects it with exit code 2 instead of clamping it or spinning.
    """
    try:
        value = float(text_value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"invalid number of seconds: {text_value!r}"
        ) from None
    if math.isnan(value) or math.isinf(value) or value <= 0.0:
        raise argparse.ArgumentTypeError(
            f"must be a positive number of seconds: {text_value!r}"
        )
    return value


def build_arg_parser() -> argparse.ArgumentParser:
    """Build the ``run-board`` command-line parser.

    Built on demand, never at import time, so importing this module has no side
    effects. The ``--db`` default is whatever
    ``storage.sqlite.resolve_db_path()`` yields at parse time (explicit path,
    then ``AGENTIC_DB_PATH``, then ``<repository root>/db/agentic.db``), so the
    board and the writers can never disagree about which file is the registry.
    """
    from storage.sqlite import resolve_db_path
    from ui.run_board_data import (
        DEFAULT_REFRESH_INTERVAL_S,
        STALE_RUNNING_AFTER_S,
    )

    parser = argparse.ArgumentParser(
        prog="agentic",
        description=(
            "agentic orchestrator command line. The interactive CLI is launched "
            "without a subcommand; the read-only run board is 'run-board'."
        ),
    )
    subparsers = parser.add_subparsers(dest="command", metavar="<command>")
    board = subparsers.add_parser(
        RUN_BOARD_COMMAND,
        help="watch the run registry in a read-only live panel",
        description=(
            "Read-only run board over the SQLite run registry: board rows, the "
            "selected run's detail pane, per-role counts and a live refresh."
        ),
    )
    board.add_argument(
        "--db",
        default=str(resolve_db_path()),
        metavar="PATH",
        help="registry database to observe (default: the resolved registry path)",
    )
    board.add_argument(
        "--refresh-interval",
        type=_positive_seconds,
        default=DEFAULT_REFRESH_INTERVAL_S,
        metavar="SECONDS",
        help=(
            "repaint period in seconds, must be positive "
            f"(default: {DEFAULT_REFRESH_INTERVAL_S})"
        ),
    )
    board.add_argument(
        "--stale-after",
        type=float,
        default=STALE_RUNNING_AFTER_S,
        metavar="SECONDS",
        help=(
            "staleness threshold in seconds "
            f"(default: {STALE_RUNNING_AFTER_S})"
        ),
    )
    board.add_argument(
        "--once",
        action="store_true",
        help="render one snapshot as plain text and exit 0",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Parse a command line and dispatch it, returning the exit code."""
    parser = build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.command == RUN_BOARD_COMMAND:
        from ui import run_board

        return run_board.run_run_board(
            db_path=args.db,
            refresh_interval=args.refresh_interval,
            stale_after=args.stale_after,
            once=args.once,
        )
    parser.print_usage(sys.stderr)
    return 2
