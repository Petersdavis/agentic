"""Stream the orchestrator agent as a subprocess for the interactive CLI.

The CLI launches the orchestrator in a child process so its stdout can be
streamed live while the master agent conversation is paused. When the child
exits, or when the user presses ``Esc`` or ``Ctrl-C``, the CLI returns to the
interactive prompt.

Every launcher-owned child spawn runs under the run lifecycle fixed by
``docs/decisions/0001-run-registry-contracts.md``: a run id is minted with
:func:`runtime.run_context.new_run_id`, the child inherits it as
``AGENTIC_RUN_ID`` (and ``AGENTIC_PARENT_RUN_ID``) alongside the unchanged
``TRACEPARENT``, a ``running`` row is created with the child pid before the
launcher waits, and the row is closed with a terminal status when the child is
done. Every registry write is best effort: no recorder failure may change the
child's return code, stdout or stderr, and none may raise out of the launcher.
"""

from __future__ import annotations

import logging
import os
import select
import signal
import socket
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Sequence

from runtime.run_context import build_child_env, get_current_run_id, new_run_id
from runtime.run_recorder import safe_create_run, safe_finish_run
from storage.run_store import (
    RUN_STATUS_CANCELLED,
    RUN_STATUS_FAILED,
    RUN_STATUS_RUNNING,
    RUN_STATUS_SUCCEEDED,
    RunStore,
)
from storage.sqlite import SqliteStore

try:  # pragma: no cover - POSIX-only helpers
    import termios
    import tty
except ImportError:  # pragma: no cover - non-POSIX platforms
    termios = None  # type: ignore[assignment]
    tty = None  # type: ignore[assignment]

REPO_ROOT = Path(__file__).resolve().parents[2]
ORCHESTRATOR_SCRIPT = REPO_ROOT / "src" / "orchestrator_agent.py"

ESC_BYTE = b"\x1b"
CTRL_C_BYTE = b"\x03"

LOGGER = logging.getLogger(__name__)

#: ``runs.role`` for an orchestrator launcher child: a member of ``ROLE_VALUES``
#: in ``src/storage/run_store.py`` (``orchestrator``, ``task_expounder``,
#: ``task_chunker``, ``task_groomer``, ``worker``, ``memory_manager``,
#: ``other``).
_RUN_ROLE = "orchestrator"

#: ``runs.pipeline`` for an orchestrator child: ``orchestrator`` is one of the
#: two named pipelines fixed by ADR 0001 (the other is ``task_groomer``).
_RUN_PIPELINE = "orchestrator"

#: Attempt number recorded when the spawn site does not track attempts.
_DEFAULT_ATTEMPT = 1


@dataclass
class OrchestratorRunResult:
    """Outcome of a streamed orchestrator subprocess."""

    output: str = ""
    returncode: Optional[int] = None
    interrupted: bool = False


@dataclass
class _ChildRun:
    """Run-registry state of one launcher-owned child process."""

    run_id: str
    parent_run_id: Optional[str]
    env: Dict[str, str]
    store: Optional[RunStore] = None
    closed: bool = False


# -- run lifecycle -------------------------------------------------------


def _resolve_run_store() -> Optional[RunStore]:
    """Resolve the run registry store, or ``None`` when it is unavailable.

    The single seam tests patch: the lifecycle builds the store nowhere else.
    ``SqliteStore()`` resolves ``AGENTIC_DB_PATH`` first and then
    ``<repo>/db/agentic.db`` and bootstraps the migrations, so a store that
    cannot be opened degrades to "no run rows" (ADR 0001's no-run-context
    case) rather than failing the launch.
    """
    try:
        return RunStore(SqliteStore())
    except Exception:  # noqa: BLE001 - instrumentation must never fail a launch
        LOGGER.warning("run lifecycle: run registry unavailable", exc_info=True)
        return None


def _prepare_child_run(
    env: Optional[Mapping[str, str]] = None,
    *,
    run_id: Optional[str] = None,
) -> _ChildRun:
    """Mint the run id and build the child environment before the spawn.

    The child pid does not exist yet, so the run row cannot be created here;
    :func:`_open_run_row` does that as soon as ``Popen`` returns. ``run_id`` is
    only passed by a caller that has to know the id before the spawn (the docker
    path, which puts it into the container's own environment as ``-e`` args).
    """
    base_env = dict(os.environ if env is None else env)
    resolved_run_id = run_id if run_id is not None else new_run_id()
    parent_run_id = get_current_run_id() or get_current_run_id(base_env)
    child_env = build_child_env(
        run_id=resolved_run_id,
        parent_run_id=parent_run_id,
        base_env=base_env,
    )
    return _ChildRun(
        run_id=resolved_run_id,
        parent_run_id=parent_run_id,
        env=child_env,
        store=_resolve_run_store(),
    )


def _hostname() -> Optional[str]:
    """Return this host's name for ``runs.host``; ``None`` when unknown."""
    try:
        return socket.gethostname()
    except Exception:  # noqa: BLE001 - host is optional metadata
        return None


def _stamp_run_row(store: RunStore, run_id: str, **columns: Any) -> None:
    """Best-effort UPDATE of ``runs`` columns ``RunStore.create_run`` cannot take.

    REPORTED API GAP: the shipped ``RunStore.create_run`` accepts only ``role``,
    ``pipeline``, ``task``, ``attempt``, ``parent_run_id``, ``prompt``,
    ``status`` and ``run_id``, and neither ``RunStore`` nor the task-006
    recorder may be changed by this task. The child pid, host, project,
    workspace, branch and model are therefore stamped with one conditional
    ``UPDATE``. The ``status = 'running'`` predicate mirrors ``close_run``, so a
    terminal row is never resurrected, and unknown (``None``) values are skipped
    so an unavailable value stays ``NULL``. A follow-up task should extend
    ``RunStore.create_run`` (and the recorder) with these columns and delete
    this shim.
    """
    values = {name: value for name, value in columns.items() if value is not None}
    if not values:
        return
    assignments = ", ".join(f"{name} = ?" for name in values)
    try:
        with store.store.transaction() as connection:
            connection.execute(
                f"UPDATE runs SET {assignments} WHERE run_id = ? AND status = ?;",
                (*values.values(), run_id, RUN_STATUS_RUNNING),
            )
    except Exception:  # noqa: BLE001 - instrumentation must never fail a launch
        LOGGER.warning(
            "run lifecycle: could not record pid/context for run_id=%s",
            run_id,
            exc_info=True,
        )


def _open_run_row(
    child: _ChildRun,
    *,
    pid: int,
    project: str,
    task_id: Optional[str],
    role: str,
    attempt: int,
    pipeline: Optional[str] = None,
    prompt: Optional[str] = None,
    workspace: Optional[str] = None,
    branch: Optional[str] = None,
    model: Optional[str] = None,
) -> None:
    """Create the ``running`` run row for an already-spawned child.

    Called immediately after ``Popen`` returns and before the launcher waits or
    streams anything, so the row carries the child pid for the whole life of the
    child. Best effort throughout: a recorder failure leaves the child alone.
    """
    if child.store is None:
        return
    created = safe_create_run(
        child.store,
        run_id=child.run_id,
        role=role,
        pipeline=pipeline,
        task=task_id,
        attempt=attempt,
        parent_run_id=child.parent_run_id,
        prompt=prompt,
    )
    if created is None:
        return
    _stamp_run_row(
        child.store,
        child.run_id,
        pid=pid,
        host=_hostname(),
        project=project,
        workspace=workspace,
        branch=branch,
        model=model,
    )


def _close_run_row(
    child: _ChildRun,
    *,
    status: str,
    error: Optional[str] = None,
) -> bool:
    """Close the child's run row with a terminal status, at most once.

    The launcher closes a run at most once per run id. Idempotency itself comes
    from ``RunStore.close_run`` (``UPDATE ... WHERE run_id = ? AND status =
    'running'``) through the task-006 recorder, so a duplicate close can never
    change a row after the first close and a recorder failure can never raise
    into the launcher.

    REPORTED API GAP: ``safe_finish_run`` forwards only ``error`` to
    ``RunStore.close_run``, so the captured stdout (``runs.output``) and any
    token total (``runs.tokens``) cannot be recorded by the launcher. Both
    columns stay ``NULL`` until the recorder accepts them; ``RunStore.close_run``
    already applies the ADR 0001 caps, so the launchers truncate nothing.
    """
    if child.store is None or child.closed:
        return False
    child.closed = True
    return safe_finish_run(child.store, child.run_id, status, error=error)


def _signal_label(returncode: int) -> str:
    """Render a negative return code as ``SIGNAME (number)``."""
    number = abs(returncode)
    try:
        name = signal.Signals(number).name
    except ValueError:
        return str(number)
    return f"{name} ({number})"


def _exit_status(*, returncode: Optional[int], interrupted: bool = False) -> str:
    """Map a child outcome onto a terminal ``runs.status`` (ADR 0001).

    ``interrupted`` is tested before the return code: a user abort is
    ``cancelled`` whatever the child exited with. A negative return code means
    the child was killed by a signal, which is also ``cancelled``.
    """
    if interrupted:
        return RUN_STATUS_CANCELLED
    if returncode == 0:
        return RUN_STATUS_SUCCEEDED
    if returncode is not None and returncode < 0:
        return RUN_STATUS_CANCELLED
    return RUN_STATUS_FAILED


def _exit_error(
    *,
    returncode: Optional[int],
    stderr: Optional[str] = None,
    interrupted: bool = False,
    timeout: Optional[float] = None,
) -> Optional[str]:
    """Build the ``runs.error`` message for a terminal status, or ``None``.

    A successful run carries no error. A failing run carries the captured
    stderr, capped by ``RunStore`` (the launchers never truncate).
    """
    if interrupted:
        message = "child run interrupted by the user"
    elif timeout is not None:
        message = f"child run timed out after {timeout} seconds"
    elif returncode == 0:
        return None
    elif returncode is not None and returncode < 0:
        message = f"child run killed by signal {_signal_label(returncode)}"
    else:
        message = f"child run exited with return code {returncode}"
    detail = (stderr or "").strip()
    return f"{message}\n{detail}" if detail else message


def _run_child_with_run_lifecycle(
    command: Sequence[str],
    *,
    project: str,
    task_id: str | None,
    role: str,
    attempt: int = 1,
    env: Mapping[str, str] | None = None,
    cwd: str | Path | None = None,
    timeout: float | None = None,
    workspace: str | None = None,
    branch: str | None = None,
    model: str | None = None,
    pipeline: str | None = None,
    prompt: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Spawn ``command`` under the launcher-owned run lifecycle (ADR 0001).

    Mints a run id, spawns the child with an environment that preserves
    ``TRACEPARENT`` and every inherited variable while adding
    ``AGENTIC_RUN_ID`` / ``AGENTIC_PARENT_RUN_ID``, creates the ``running`` run
    row with the child pid before waiting, waits via ``communicate``, and closes
    the row with the status derived from the return code. On timeout the child
    is killed, the row is closed as ``cancelled`` with the timeout recorded, and
    ``subprocess.TimeoutExpired`` is re-raised exactly as ``subprocess.run`` did.

    The orchestrator's own spawn site streams stdout line by line, so it drives
    the same :func:`_prepare_child_run` / :func:`_open_run_row` /
    :func:`_close_run_row` steps directly; this capture-mode entry point is the
    shared contract for callers (and tests) that only need the outcome.
    """
    child = _prepare_child_run(env)
    proc = subprocess.Popen(
        list(command),
        cwd=None if cwd is None else str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=child.env,
    )
    _open_run_row(
        child,
        pid=proc.pid,
        project=project,
        task_id=task_id,
        role=role,
        attempt=attempt,
        pipeline=pipeline,
        prompt=prompt,
        workspace=workspace,
        branch=branch,
        model=model,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        stdout, stderr = proc.communicate()
        _close_run_row(
            child,
            status=RUN_STATUS_CANCELLED,
            error=_exit_error(returncode=None, stderr=stderr, timeout=timeout),
        )
        raise subprocess.TimeoutExpired(
            list(command), timeout, output=stdout, stderr=stderr
        )

    _close_run_row(
        child,
        status=_exit_status(returncode=proc.returncode),
        error=_exit_error(returncode=proc.returncode, stderr=stderr),
    )
    return subprocess.CompletedProcess(list(command), proc.returncode, stdout, stderr)


# -- orchestrator streaming ----------------------------------------------


def _build_command(
    project: str,
    script_path: Path,
    max_iterations: Optional[int] = None,
) -> list[str]:
    cmd = [sys.executable, str(script_path), "--project", project]
    if max_iterations is not None:
        cmd += ["--max-iterations", str(max_iterations)]
    return cmd


def _interrupt_process(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.send_signal(signal.SIGINT)
    except Exception:  # noqa: BLE001 - best-effort termination
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001
            pass
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass


def _monitor_escape(stdin_fd: int, proc: subprocess.Popen[str]) -> bool:
    """Watch stdin for ESC or Ctrl-C in cbreak mode.

    Returns True when an interrupt key was pressed. Returns False when the
    child process exits first.
    """
    if termios is None or tty is None:
        return False
    try:
        old_attrs = termios.tcgetattr(stdin_fd)
    except Exception:  # noqa: BLE001 - not a controllable terminal
        return False

    try:
        tty.setcbreak(stdin_fd)
        while proc.poll() is None:
            try:
                ready, _, _ = select.select([stdin_fd], [], [], 0.05)
            except (OSError, ValueError):
                break
            if not ready:
                continue
            try:
                data = os.read(stdin_fd, 1)
            except OSError:
                break
            if data in (ESC_BYTE, CTRL_C_BYTE):
                return True
    finally:
        try:
            termios.tcsetattr(stdin_fd, termios.TCSADRAIN, old_attrs)
        except Exception:  # noqa: BLE001
            pass
    return False


def run_orchestrator_stream(
    project: str,
    prompt: str = "",
    *,
    write: Callable[[str], None] = print,
    command: Optional[Sequence[str]] = None,
    script_path: Optional[Path] = None,
    cwd: Optional[Path] = None,
    env: Optional[Dict[str, str]] = None,
    max_iterations: Optional[int] = None,
    stdin: Optional[Any] = None,
) -> OrchestratorRunResult:
    """Run the orchestrator subprocess, streaming stdout line by line."""
    resolved_script = Path(script_path) if script_path is not None else ORCHESTRATOR_SCRIPT
    if command is None:
        cmd = _build_command(project, resolved_script, max_iterations=max_iterations)
    else:
        cmd = list(command)
    resolved_env = dict(os.environ if env is None else env)
    for key in ("TRACEPARENT", "TRACESTATE"):
        if os.environ.get(key):
            resolved_env.setdefault(key, os.environ[key])

    child = _prepare_child_run(resolved_env)
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd or REPO_ROOT),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        env=child.env,
    )
    assert proc.stdin is not None and proc.stdout is not None
    _open_run_row(
        child,
        pid=proc.pid,
        project=project,
        task_id=None,
        role=_RUN_ROLE,
        attempt=_DEFAULT_ATTEMPT,
        pipeline=_RUN_PIPELINE,
        prompt=prompt or None,
        workspace=str(cwd or REPO_ROOT),
    )

    try:
        if prompt:
            proc.stdin.write(prompt)
            if not prompt.endswith("\n"):
                proc.stdin.write("\n")
        proc.stdin.close()
    except BrokenPipeError:
        pass

    output_lines: list[str] = []

    def _reader() -> None:
        try:
            for line in proc.stdout:
                text = line.rstrip("\n")
                output_lines.append(text)
                try:
                    write(text)
                except Exception:  # noqa: BLE001 - output callback must not crash
                    pass
        except Exception:  # noqa: BLE001 - stream may close on interrupt
            pass

    reader = threading.Thread(target=_reader, name="orchestrator-stdout", daemon=True)
    reader.start()

    interrupted = False
    try:
        stdin_stream = stdin if stdin is not None else sys.stdin
        try:
            stdin_fd = stdin_stream.fileno() if stdin_stream.isatty() else None
        except Exception:  # noqa: BLE001 - stdin may not support isatty/fileno
            stdin_fd = None

        if stdin_fd is not None:
            interrupted = _monitor_escape(stdin_fd, proc)
        else:
            proc.wait()

        if interrupted:
            _interrupt_process(proc)
    except KeyboardInterrupt:
        interrupted = True
        _interrupt_process(proc)

    try:
        returncode = proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        _interrupt_process(proc)
        returncode = proc.returncode

    reader.join(timeout=5)
    merged_output = "\n".join(output_lines)
    _close_run_row(
        child,
        status=_exit_status(returncode=returncode, interrupted=interrupted),
        error=_exit_error(
            returncode=returncode,
            stderr=merged_output,
            interrupted=interrupted,
        ),
    )
    return OrchestratorRunResult(
        output=merged_output,
        returncode=returncode,
        interrupted=interrupted,
    )
