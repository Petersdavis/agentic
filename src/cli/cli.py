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
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Literal, Optional

from prompt_toolkit import PromptSession
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.key_binding import KeyBindings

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
    ) -> None:
        self.active_project: Optional[str] = active_project
        self._output = output
        self._on_prompt: PromptHandler = on_prompt or echo_prompt
        self._on_agent: AgentHandler = on_agent or self._default_agent
        self._on_query: QueryHandler = on_query or self._default_query
        self._on_execute: ExecuteHandler = on_execute or self._default_execute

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
        selector = command.target
        if not selector:
            current = self.active_project or "<none>"
            return f"active project: {current}"
        self.active_project = selector
        return f"active project: {selector}"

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
