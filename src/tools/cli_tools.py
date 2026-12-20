"""LangChain tools that invoke project CLI entrypoints for the master agent.

* ``run_pipeline`` runs ``src/pipelines/<pipeline>.py --project <id>`` with an
  optional prompt on stdin.
* ``run_agent`` runs ``src/exec_agent.py <role>.agents.md`` with a prompt on
  stdin.

Subprocess execution is injectable via ``runner`` so tests can assert on the
exact command without spawning child processes.

Active project context (``docs/decisions/0003-project-context-env.md``)
-----------------------------------------------------------------------
``run_pipeline`` and ``run_agent`` take an OPTIONAL ``project`` argument. The
project is resolved through :func:`runtime.project_context.resolve_project`:
an explicit non-blank argument wins, else ``AGENTIC_PROJECT_ID`` from the
process environment, else an error (``run_pipeline``) or no project
(``run_agent``, best effort, because ``exec_agent.py`` takes no ``--project``).
``run_pipeline`` never falls back to a default project. ``run_pipeline``
resolves without a registry store so a tool call in a process with no database
keeps working; the session owner (``Cli`` on ``/project``) validates against the
``projects`` registry.

The resolved context is scoped with
:func:`runtime.project_context.child_project_context` around the runner call —
the injected runner contract is fixed at four positional arguments, so the
context cannot ride along as a fifth argument. ``_run_command`` reads that scope
(falling back to ``AGENTIC_PROJECT_ID``) and passes an explicit child
environment snapshot as ``env=`` to ``subprocess.Popen``; ``os.environ`` is
never mutated by a tool call. The snapshot carries the three
``AGENTIC_PROJECT_*`` values (popping unknown ones so a stale value for a
different project cannot leak) and leaves the inherited run-id variables
unchanged.

Context echo (DELIBERATE DEVIATION, orchestrator ruling R3)
-----------------------------------------------------------
The ADR says "every tool result states the resolved context". The echo is the
leading line ``project=<id> root=<path> plan_id=<plan_id>`` (``-`` for an
unknown value), with `` override=explicit env_project=<AGENTIC_PROJECT_ID>``
appended when an explicit argument overrode a different environment value. It is
emitted ONLY when the project came from the environment (``project`` omitted or
blank) or when an explicit argument overrode a different environment value.
It is NOT emitted for a lone explicit argument: that argument is already visible
in the tool-call log, and the frozen regression tests in
``tests/test_cli_tools_streaming.py`` pin the exact byte-for-byte result string
for an explicit ``project='demo'`` with no ambient project. The echo line is
never truncated; the 20,000-character truncation applies to the command output
only. Error strings (unknown pipeline, missing prompt, unknown role, resolution
failure) are returned as today, without an echo line.

Streamed subprocess execution
-----------------------------
``_run_command`` streams both pipes line by line: one reader thread per pipe,
one stdin feeder thread, and never ``communicate()`` once the readers have
started, so a child writing large volumes to stdout and stderr at the same time
cannot deadlock the parent. When the process has a run context
(``AGENTIC_RUN_ID``, see :func:`runtime.run_context.get_current_run_id`) the
streamed output is also recorded in ``run_events`` through the recorder facade,
following the stream-to-event mapping of
``docs/decisions/0001-run-registry-contracts.md``: one ``tool_call`` at spawn,
one ``tool_result`` per non-empty output line (blank lines skipped, capped at
``MAX_STREAM_EVENTS_PER_COMMAND`` per command), and one final aggregate
``tool_result`` carrying the exit code, the duration and the captured streams. A
single writer thread drains the line queue so interleaved stdout/stderr lines
keep their observed order. Without a run context no registry work happens at
all - the store is not even resolved.
"""

from __future__ import annotations

import logging
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, List, Optional, Sequence

from langchain_core.tools import BaseTool, tool

from runtime.project_context import (
    ProjectContext,
    ProjectResolutionError,
    build_project_child_env,
    child_project_context,
    effective_child_project_context,
    format_project_context,
    get_env_project_context,
    resolve_project,
)
from runtime.run_context import get_current_run_id
from runtime.run_recorder import safe_append_event
from storage.run_store import RunStore
from storage.sqlite import SqliteStore

LOGGER = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[2]

DEFAULT_PIPELINES: tuple[str, ...] = (
    "task_groomer",
    "repo_ingestion",
    "worker_agent",
    "review_agent",
    "merge_agent",
)
DEFAULT_AGENT_ROLES: tuple[str, ...] = (
    "task_manager",
    "memory_manager",
    "task_groomer",
    "task_expounder",
    "task_chunker",
    "repo_ingestion",
    "orchestrator",
    "reviewer",
    "merge",
)
DEFAULT_COMMAND_TIMEOUT = 600.0
DEFAULT_MAX_OUTPUT_CHARS = 20_000

#: Streamed ``tool_result`` line events recorded per command invocation
#: (``docs/decisions/0001-run-registry-contracts.md``).
MAX_STREAM_EVENTS_PER_COMMAND = 200

#: ``tool_call.tool`` value. ``_run_command`` is shared by ``run_pipeline`` and
#: ``run_agent``, so it records the tool family rather than one entrypoint.
_TOOL_NAME = "cli_tools"

CommandRunner = Callable[[Sequence[str], str, Path, float], str]


def _resolve_run_store() -> Optional[RunStore]:
    """Resolve the run registry store, or ``None`` when it is unavailable.

    The single seam tests patch. Only called when a run context exists, so a
    CLI tool call in a process with no run context never opens (or creates) the
    registry database.
    """
    try:
        return RunStore(SqliteStore())
    except Exception:  # noqa: BLE001 - instrumentation must never fail a tool call
        LOGGER.warning("cli tools: run registry unavailable", exc_info=True)
        return None


def _truncate_output(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2
    omitted = len(text) - limit
    return (
        f"{text[:half]}\n"
        f"... [{omitted} character(s) omitted] ...\n"
        f"{text[-(limit - half):]}"
    )


def _elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


# -- project context echo (ADR 0003, ruling R3) --------------------------


def _project_echo_line(
    context: Optional[ProjectContext], argument: Optional[str]
) -> Optional[str]:
    """Return the leading resolved-context line, or ``None`` when not echoed.

    Emitted only when the project was resolved from the environment (argument
    omitted or blank) OR when an explicit argument overrode a different
    ``AGENTIC_PROJECT_ID`` value; a lone explicit argument is already visible in
    the tool-call log and is not echoed (ruling R3).
    """
    if context is None:
        return None
    explicit = str(argument or "").strip()
    if explicit and not context.overridden:
        return None
    env_context = get_env_project_context()
    env_project_id = env_context.project_id if env_context is not None else None
    return format_project_context(context, env_project_id=env_project_id)


def _compose_result(
    output: str, echo: Optional[str], max_output_chars: int
) -> str:
    """Truncate the command output only and prepend the echo line, if any."""
    truncated = _truncate_output(output, max_output_chars)
    if echo is None:
        return truncated
    return f"{echo}\n{truncated}"


def _best_effort_project(
    argument: Optional[str],
) -> Optional[ProjectContext]:
    """Resolve a project for ``run_agent``, returning ``None`` when unknown.

    ``run_agent`` does not require a project (``exec_agent.py`` takes no
    ``--project``), so an unsatisfiable resolution spawns with an untouched
    snapshot instead of failing the call.
    """
    try:
        return resolve_project(argument)
    except ProjectResolutionError:
        return None


# -- stream-to-event recording -------------------------------------------


def _event_line(chunk: str) -> Optional[str]:
    """Return the event-ready text of one read line, or ``None`` when blank."""
    text = chunk.rstrip("\r\n")
    return text if text.strip() else None


def _record_stream_event(
    run_id: str,
    stream_name: str,
    chunk: str,
    *,
    store: Optional[RunStore] = None,
) -> bool:
    """Append one streamed output line as a ``tool_result`` event.

    Blank lines are skipped and never emitted. The line is passed through
    verbatim: the per-field caps (``line <= 1000``) and the 32768-byte payload
    limit are applied in one place, ``RunStore.prepare_event_payload``.
    ``_run_command`` injects the store it already resolved; without one the
    module seam is asked, and an unavailable registry records nothing.
    """
    line = _event_line(chunk)
    if line is None:
        return False
    resolved_store = store if store is not None else _resolve_run_store()
    if resolved_store is None:
        return False
    payload: dict[str, Any] = {
        "stream": stream_name,
        "line": line,
        "exit_code": None,
        "duration_ms": None,
        "stdout": "",
        "stderr": "",
        "truncated": False,
        "dropped_lines": 0,
    }
    return safe_append_event(resolved_store, "tool_result", payload, run_id=run_id)


class _StreamEmitter:
    """Turn one command's streamed output into ordered ``run_events`` rows.

    Reader threads hand lines to :meth:`enqueue`; a single writer thread drains
    that queue and appends the ``tool_result`` line events, so interleaved
    stdout/stderr lines keep their observed order through ``seq``. At most
    :data:`MAX_STREAM_EVENTS_PER_COMMAND` line events are written per command;
    every line past the cap is counted and reported on the final aggregate
    event, which is emitted even when the cap was reached.
    """

    def __init__(self, store: RunStore, run_id: str) -> None:
        self._store = store
        self._run_id = run_id
        self._queue: "queue.Queue[Optional[tuple[str, str]]]" = queue.Queue()
        self._thread: Optional[threading.Thread] = None
        self._line_events = 0
        self._dropped_lines = 0

    def record_tool_call(
        self, command_line: str, command: Sequence[str], cwd: Path
    ) -> None:
        """Append the ``tool_call`` event that opens this command's timeline."""
        payload: dict[str, Any] = {
            "tool": _TOOL_NAME,
            "command": command_line,
            "args": list(command),
            "cwd": str(cwd),
        }
        safe_append_event(self._store, "tool_call", payload, run_id=self._run_id)

    def start(self) -> None:
        """Start the single writer thread that drains the line queue."""
        self._thread = threading.Thread(
            target=self._drain, name="cli-tools-event-writer", daemon=True
        )
        self._thread.start()

    def enqueue(self, stream_name: str, chunk: str) -> None:
        """Hand one read line to the writer thread; never blocks."""
        self._queue.put((stream_name, chunk))

    def finish(
        self,
        *,
        exit_code: Optional[int],
        duration_ms: int,
        stdout: str,
        stderr: str,
    ) -> None:
        """Drain every queued line, then append the final aggregate event."""
        if self._thread is not None:
            self._queue.put(None)
            self._thread.join()
            self._thread = None
        payload: dict[str, Any] = {
            "stream": None,
            "line": "",
            "exit_code": exit_code,
            "duration_ms": duration_ms,
            "stdout": stdout,
            "stderr": stderr,
            "truncated": self._dropped_lines > 0,
            "dropped_lines": self._dropped_lines,
        }
        safe_append_event(self._store, "tool_result", payload, run_id=self._run_id)

    def _drain(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            stream_name, chunk = item
            if _event_line(chunk) is None:
                continue
            if self._line_events >= MAX_STREAM_EVENTS_PER_COMMAND:
                self._dropped_lines += 1
                continue
            self._line_events += 1
            _record_stream_event(self._run_id, stream_name, chunk, store=self._store)


# -- subprocess plumbing -------------------------------------------------


def _pump_stream(
    stream: Any,
    stream_name: str,
    buffer: List[str],
    emit: Optional[Callable[[str, str], None]],
) -> None:
    """Drain one pipe line by line into ``buffer`` and feed ``emit``.

    Chunks are buffered verbatim - no stripping, no joining - so the caller can
    rebuild the stream exactly as ``subprocess.run`` returned it. ``emit`` only
    enqueues: a reader thread never writes an event itself.
    """
    if stream is None:
        return
    try:
        while True:
            chunk = stream.readline()
            if not chunk:
                return
            buffer.append(chunk)
            if emit is not None:
                emit(stream_name, chunk)
    except (OSError, ValueError):
        return
    finally:
        try:
            stream.close()
        except OSError:
            pass


def _feed_stdin(stream: Any, stdin_text: str) -> None:
    """Write ``stdin_text`` to the child and close the pipe.

    Its own thread, so a child that never reads a large stdin cannot block the
    readers; a child that exits early just breaks the pipe, which is ignored.
    """
    if stream is None:
        return
    try:
        if stdin_text:
            stream.write(stdin_text)
        stream.flush()
    except (OSError, ValueError):
        pass
    finally:
        try:
            stream.close()
        except (OSError, ValueError):
            pass


def _wait_for_exit(
    proc: subprocess.Popen[str], timeout: float
) -> tuple[Optional[int], bool]:
    """Wait for ``proc``, killing it on timeout; report the return code."""
    try:
        return proc.wait(timeout=timeout), False
    except subprocess.TimeoutExpired:
        proc.kill()
        return proc.wait(), True


def _run_command(
    command: Sequence[str],
    stdin_text: str,
    cwd: Path,
    timeout: float,
) -> str:
    joined_command = " ".join(command)
    run_id = get_current_run_id()
    store = _resolve_run_store() if run_id else None
    emitter = (
        _StreamEmitter(store, run_id)
        if run_id is not None and store is not None
        else None
    )
    if emitter is not None:
        emitter.record_tool_call(joined_command, command, cwd)
        emitter.start()

    # Explicit child environment snapshot (ADR 0003): the resolved project
    # context as scoped by the tool call, else the ambient AGENTIC_PROJECT_ID.
    # No run id is supplied here, so the child inherits AGENTIC_RUN_ID /
    # AGENTIC_PARENT_RUN_ID unchanged; os.environ is never mutated.
    child_env = build_project_child_env(effective_child_project_context())

    started = time.monotonic()
    stdout_chunks: List[str] = []
    stderr_chunks: List[str] = []
    try:
        proc = subprocess.Popen(
            list(command),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(cwd),
            text=True,
            encoding="utf-8",
            errors="replace",
            env=child_env,
        )
    except OSError as exc:
        if emitter is not None:
            emitter.finish(
                exit_code=None,
                duration_ms=_elapsed_ms(started),
                stdout="",
                stderr="",
            )
        return f"failed to run {joined_command}: {exc}"

    emit = emitter.enqueue if emitter is not None else None
    readers = [
        threading.Thread(
            target=_pump_stream,
            args=(proc.stdout, "stdout", stdout_chunks, emit),
            name="cli-tools-stdout-reader",
            daemon=True,
        ),
        threading.Thread(
            target=_pump_stream,
            args=(proc.stderr, "stderr", stderr_chunks, emit),
            name="cli-tools-stderr-reader",
            daemon=True,
        ),
    ]
    for reader in readers:
        reader.start()
    feeder = threading.Thread(
        target=_feed_stdin,
        args=(proc.stdin, stdin_text),
        name="cli-tools-stdin-feeder",
        daemon=True,
    )
    feeder.start()

    try:
        exit_code, timed_out = _wait_for_exit(proc, timeout)
    finally:
        for reader in readers:
            reader.join()
        feeder.join()

    stdout_text = "".join(stdout_chunks).strip()
    stderr_text = "".join(stderr_chunks).strip()
    if emitter is not None:
        emitter.finish(
            exit_code=exit_code,
            duration_ms=_elapsed_ms(started),
            stdout=stdout_text,
            stderr=stderr_text,
        )

    if timed_out:
        return f"timed out after {timeout:g}s: {joined_command}"
    lines = [f"exit_code: {exit_code}"]
    if stdout_text:
        lines.append(f"stdout:\n{stdout_text}")
    if stderr_text:
        lines.append(f"stderr:\n{stderr_text}")
    if not stdout_text and not stderr_text:
        lines.append("(no output)")
    return "\n".join(lines)


def _normalize_role(role: str) -> str:
    name = str(role or "").strip().lower()
    suffix = ".agents.md"
    if name.endswith(suffix):
        name = name[: -len(suffix)]
    return name


def build_cli_tools(
    *,
    root: Optional[Path] = None,
    pipelines: Sequence[str] = DEFAULT_PIPELINES,
    roles: Sequence[str] = DEFAULT_AGENT_ROLES,
    timeout: float = DEFAULT_COMMAND_TIMEOUT,
    max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
    runner: Optional[CommandRunner] = None,
) -> List[BaseTool]:
    """Build CLI invocation tools bound to ``root`` and allowed entrypoints."""
    resolved_root = Path(root or REPO_ROOT).resolve()
    pipelines_dir = resolved_root / "src" / "pipelines"
    roles_dir = resolved_root / "src" / "roles"
    exec_agent_script = resolved_root / "src" / "exec_agent.py"
    allowed_pipelines = tuple(pipelines)
    allowed_roles = tuple(roles)
    execute = runner or _run_command

    pipeline_summaries = {
        "task_groomer": "turns a request into worker-ready task JSON",
        "repo_ingestion": "rebuilds file/folder memories for a project",
        "worker_agent": "implements a task",
        "review_agent": "validates a task",
        "merge_agent": "merges a task",
    }
    allowed_summaries = "; ".join(
        f"{name} {pipeline_summaries[name]}"
        for name in allowed_pipelines
        if name in pipeline_summaries
    )
    pipeline_description = (
        "Run a repository pipeline CLI with a project id and optional stdin "
        "prompt. Allowed pipelines: "
        f"{', '.join(allowed_pipelines)}"
        + (f". {allowed_summaries}" if allowed_summaries else "")
        + ". The project argument is optional and defaults to the active "
        "project (AGENTIC_PROJECT_ID) from the process environment. "
        "Returns exit code and captured stdout/stderr."
    )
    agent_description = (
        "Invoke a role through the generic role runner (src/exec_agent.py) "
        "with a prompt on stdin. Allowed roles: "
        f"{', '.join(allowed_roles)}. Use for task_manager and memory_manager "
        "CRUD or curation requests."
    )

    @tool("run_pipeline", description=pipeline_description)
    def run_pipeline(
        pipeline: str,
        project: Optional[str] = None,
        prompt: str = "",
        dry_run: bool = False,
        limit_files: Optional[int] = None,
        limit_folders: Optional[int] = None,
    ) -> str:
        name = str(pipeline or "").strip()
        if name not in allowed_pipelines:
            return (
                f"unknown pipeline '{name}'; allowed: "
                f"{', '.join(allowed_pipelines)}"
            )
        try:
            context = resolve_project(project)
        except ProjectResolutionError as exc:
            return str(exc)
        echo = _project_echo_line(context, project)
        script = pipelines_dir / f"{name}.py"
        if not script.is_file():
            return f"pipeline script not found: {script}"
        if name != "repo_ingestion" and not str(prompt or "").strip():
            return f"pipeline '{name}' requires a non-empty prompt"
        if name != "repo_ingestion" and (
            dry_run or limit_files is not None or limit_folders is not None
        ):
            return (
                "dry_run, limit_files, and limit_folders only apply to "
                "repo_ingestion"
            )

        command: List[str] = [
            sys.executable,
            str(script),
            "--project",
            context.project_id,
        ]
        if name == "repo_ingestion":
            if dry_run:
                command.append("--dry-run")
            if limit_files is not None:
                command.extend(["--limit-files", str(limit_files)])
            if limit_folders is not None:
                command.extend(["--limit-folders", str(limit_folders)])

        with child_project_context(context):
            output = execute(command, str(prompt or ""), resolved_root, timeout)
        return _compose_result(output, echo, max_output_chars)

    @tool("run_agent", description=agent_description)
    def run_agent(
        role: str, prompt: str, project: Optional[str] = None
    ) -> str:
        name = _normalize_role(role)
        if name not in allowed_roles:
            return f"unknown role '{role}'; allowed: {', '.join(allowed_roles)}"
        if not str(prompt or "").strip():
            return "run_agent requires a non-empty prompt"
        role_file = roles_dir / f"{name}.agents.md"
        if not role_file.is_file():
            return f"role file not found: {role_file}"
        if not exec_agent_script.is_file():
            return f"exec_agent script not found: {exec_agent_script}"

        # Best effort: explicit argument, else AGENTIC_PROJECT_ID, else None
        # (spawn with an untouched snapshot, no echo, no error).
        context = _best_effort_project(project)
        echo = _project_echo_line(context, project)
        command: List[str] = [
            sys.executable,
            str(exec_agent_script),
            str(role_file),
        ]
        with child_project_context(context):
            output = execute(command, str(prompt), resolved_root, timeout)
        return _compose_result(output, echo, max_output_chars)

    return [run_pipeline, run_agent]
