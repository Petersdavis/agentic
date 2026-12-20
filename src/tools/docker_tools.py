"""Docker execution tools for running tasks inside isolated project containers.

Every container spawn is a launcher-owned child run under
``docs/decisions/0001-run-registry-contracts.md``: a run id is minted, the
``docker`` client is spawned with ``AGENTIC_RUN_ID`` / ``AGENTIC_PARENT_RUN_ID``
in its environment (alongside the unchanged ``TRACEPARENT``) and with the same
ids passed into the container itself as ``-e`` arguments, a ``running`` row is
created with the client pid before the command is awaited, and the row is
closed with a terminal status afterwards. Registry writes are best effort: no
recorder failure may change the command's output text, exit code, timeout or
error string, and none may raise out of the tool.
"""

from __future__ import annotations

import logging
import os
import signal
import socket
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from langchain_core.tools import tool

from runtime.project_context import (
    ENV_PLAN_ID,
    ENV_PROJECT_ID,
    ENV_PROJECT_ROOT,
)
from runtime.run_context import (
    ENV_PARENT_RUN_ID,
    ENV_RUN_ID,
    build_child_env,
    get_current_run_id,
    new_run_id,
)
from runtime.run_recorder import safe_create_run, safe_finish_run
from storage.run_store import (
    RUN_STATUS_CANCELLED,
    RUN_STATUS_FAILED,
    RUN_STATUS_RUNNING,
    RUN_STATUS_SUCCEEDED,
    RunStore,
)
from storage.sqlite import SqliteStore

LOGGER = logging.getLogger(__name__)

#: ``runs.role`` for a docker spawn: an arbitrary containerised command belongs
#: to no named role, so it lands in the ``other`` bucket of ``ROLE_VALUES``
#: (``orchestrator``, ``task_expounder``, ``task_chunker``, ``task_groomer``,
#: ``worker``, ``memory_manager``, ``other``).
_RUN_ROLE = "other"

#: ``runs.pipeline`` for a docker spawn: ``NULL`` — ADR 0001 defines ``NULL`` as
#: "not part of a named pipeline", which is what a bare docker command is.
_RUN_PIPELINE: Optional[str] = None

#: Attempt number recorded when the spawn site does not track attempts.
_DEFAULT_ATTEMPT = 1

_FORWARDED_ENV_KEYS = (
    "DEEPSEEK_API_KEY",
    "DEEPSEEK_BASE_URL",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "AGENTIC_DB_PATH",
    "AGENTIC_OTEL_ENDPOINT",
    "TRACEPARENT",
    "TRACESTATE",
    ENV_RUN_ID,
    ENV_PARENT_RUN_ID,
    ENV_PROJECT_ID,
    ENV_PROJECT_ROOT,
    ENV_PLAN_ID,
)


def _docker_env_args() -> List[str]:
    """Build ``-e`` args forwarding runtime secrets without persisting them."""
    args: List[str] = []
    for key in _FORWARDED_ENV_KEYS:
        value = os.environ.get(key)
        if value:
            args.extend(["-e", f"{key}={value}"])
    return args


def _run_context_env_args(run_id: str, parent_run_id: Optional[str]) -> List[str]:
    """Build ``-e`` args that put the minted run context inside the container.

    ``_docker_env_args`` forwards the *client's* environment; the container has
    its own, so the freshly minted ids are passed explicitly (ADR 0001: children
    spawned through Docker inherit them). These args follow the forwarded keys,
    so a later ``-e`` for the same key wins over an ambient value inherited from
    the launcher.
    """
    args = ["-e", f"{ENV_RUN_ID}={run_id}"]
    if parent_run_id:
        args.extend(["-e", f"{ENV_PARENT_RUN_ID}={parent_run_id}"])
    return args


def _ambient_project_id() -> Optional[str]:
    """Return the session's active project id (ADR 0003), or ``None``.

    ``docker_exec`` takes no project argument; the active project is tracked in
    the process environment by the session that owns it. Unset leaves
    ``runs.project`` NULL.
    """
    value = os.environ.get(ENV_PROJECT_ID, "").strip()
    return value or None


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
    cannot be opened degrades to "no run rows" (ADR 0001's no-run-context case)
    rather than failing the docker call.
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
    passed by ``docker_exec``, which has to know the id before the spawn because
    it also injects it into the container as ``-e`` arguments.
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
    project: Optional[str],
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

    Called immediately after ``Popen`` returns and before the launcher waits on
    the child, so the row carries the child pid for its whole life. Best effort
    throughout: a recorder failure leaves the child alone.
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


def _exit_status(*, returncode: Optional[int]) -> str:
    """Map a child outcome onto a terminal ``runs.status`` (ADR 0001).

    Zero is ``succeeded``; a negative return code means the child was killed by
    a signal, which is ``cancelled``; anything else is ``failed``.
    """
    if returncode == 0:
        return RUN_STATUS_SUCCEEDED
    if returncode is not None and returncode < 0:
        return RUN_STATUS_CANCELLED
    return RUN_STATUS_FAILED


def _exit_error(
    *,
    returncode: Optional[int],
    stderr: Optional[str] = None,
    timeout: Optional[float] = None,
) -> Optional[str]:
    """Build the ``runs.error`` message for a terminal status, or ``None``.

    A successful run carries no error. A failing run carries the captured
    stderr, capped by ``RunStore`` (the launchers never truncate).
    """
    if timeout is not None:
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
    run_id: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Spawn ``command`` under the launcher-owned run lifecycle (ADR 0001).

    Mints a run id, spawns the child with an environment that preserves
    ``TRACEPARENT`` and every inherited variable while adding
    ``AGENTIC_RUN_ID`` / ``AGENTIC_PARENT_RUN_ID``, creates the ``running`` run
    row with the child pid before waiting, waits via ``communicate``, and closes
    the row with the status derived from the return code. On timeout the child
    is killed, the row is closed as ``cancelled`` with the timeout recorded, and
    ``subprocess.TimeoutExpired`` is re-raised exactly as ``subprocess.run`` did.

    ``run_id`` lets ``docker_exec`` pre-mint the id so the same id can be passed
    into the container as ``-e`` arguments before the spawn; when omitted a
    fresh id is minted here. ``project`` is annotated ``str`` per the launcher
    API, but ``docker_exec`` has no project parameter: it passes the ambient
    ``AGENTIC_PROJECT_ID`` (ADR 0003) when the session sets one and ``None``
    otherwise, which leaves the column ``NULL``.
    """
    child = _prepare_child_run(env, run_id=run_id)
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


# -- docker tool ---------------------------------------------------------


@tool
def docker_exec(
    image: str,
    command: str,
    workspace_path: str,
    agents_md_path: Optional[str] = None,
    env_vars: Optional[Dict[str, str]] = None,
    timeout: int = 300,
    repo_root: Optional[str] = None,
) -> str:
    """Execute a command inside an isolated Docker container.

    Two mounting modes are supported:

    * **Repo mode** (``repo_root`` supplied): the entire repository is bind-mounted
      at its *original absolute host path* inside the container, and the container
      working directory is set to the worktree's absolute path. This keeps linked
      git worktrees fully functional inside the container, because the worktree's
      ``.git`` file points at ``<repo>/.git/worktrees/<name>`` and that path now
      resolves identically inside and outside the container.

    * **Legacy mode** (no ``repo_root``): only ``workspace_path`` is mounted at
      ``/workspace``. Git commands will not work for linked worktrees in this mode.

    Args:
        image: Docker image name (e.g. 'agentic-pdm:latest', 'agentic-firebase:latest', 'agentic-android:latest').
        command: Command string to execute inside the container.
        workspace_path: Host directory for the task worktree.
        agents_md_path: Optional path to AGENTS.md to mount read-only.
        env_vars: Optional extra environment variables to inject.
        timeout: Execution timeout in seconds.
        repo_root: Optional host path to the repository root. When provided, the
            whole repo is mounted at the same absolute path and the container cwd
            is set to ``workspace_path``.
    """
    abs_workspace = str(Path(workspace_path).resolve())
    if not os.path.exists(abs_workspace):
        return f"Error: Workspace path '{abs_workspace}' does not exist on host."

    abs_repo_root: Optional[str] = None
    if repo_root:
        candidate = str(Path(repo_root).resolve())
        if os.path.isdir(candidate):
            abs_repo_root = candidate

    # Resolve AGENTS.md path if not explicitly provided
    resolved_agents_md = None
    if agents_md_path and os.path.exists(agents_md_path):
        resolved_agents_md = str(Path(agents_md_path).resolve())
    else:
        ws_p = Path(abs_workspace)
        candidates = [
            ws_p / "AGENTS.md",
            ws_p.parent / "AGENTS.md",
            ws_p.parent.parent / "AGENTS.md",
            ws_p.parent.parent / "projects" / "AGENTS.md",
        ]
        for c in candidates:
            if c.is_file():
                resolved_agents_md = str(c.resolve())
                break

    # Mint the run id before the command is assembled: the container itself has
    # to receive it as an ``-e`` argument (ADR 0001).
    run_id = new_run_id()
    parent_run_id = get_current_run_id()

    # Build docker run command
    docker_cmd: List[str] = [
        "docker", "run", "--rm",
        "-u", f"{os.getuid()}:{os.getgid()}",
    ]

    has_python_env = False
    top_venv: Optional[Path] = None
    if abs_repo_root:
        # Repo mode: mount the whole repository at its original absolute path so
        # linked worktree gitdir pointers resolve identically inside the container.
        docker_cmd.extend(["-v", f"{abs_repo_root}:{abs_repo_root}"])
        container_workdir = abs_workspace
        repo_root_p = Path(abs_repo_root)
        ws_p_resolved = Path(abs_workspace)
        top_venv = repo_root_p / ".venv"
        has_python_env = top_venv.is_dir() or (repo_root_p / "pyproject.toml").is_file()
        if has_python_env and ws_p_resolved != repo_root_p:
            top_venv.mkdir(exist_ok=True)
            if ws_p_resolved.is_dir():
                (ws_p_resolved / ".venv").mkdir(exist_ok=True)
            wt_venv = str(ws_p_resolved / ".venv")
            docker_cmd.extend(["-v", f"{top_venv}:{wt_venv}"])
        if resolved_agents_md:
            docker_cmd.extend(["-v", f"{resolved_agents_md}:{resolved_agents_md}:ro"])
    else:
        # Legacy mode: mount only the worktree at /workspace.
        docker_cmd.extend(["-v", f"{abs_workspace}:/workspace"])
        container_workdir = "/workspace"
        if resolved_agents_md:
            docker_cmd.extend(["-v", f"{resolved_agents_md}:/workspace/AGENTS.md:ro"])

    docker_cmd.extend([
        "-w", container_workdir,
    ])

    if has_python_env and top_venv is not None:
        active_venv = str(Path(container_workdir) / ".venv")
        if (top_venv / "pyvenv.cfg").is_file():
            docker_cmd.extend(["-e", f"VIRTUAL_ENV={active_venv}"])
        pythonpath_parts = [
            container_workdir,
            f"{active_venv}/lib/python3.14/site-packages",
            "/usr/local/lib/python3.14/site-packages",
        ]
        docker_cmd.extend([
            "-e", f"PATH={active_venv}/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "-e", f"PYTHONPATH={':'.join(pythonpath_parts)}",
        ])

    # Forward runtime secrets from the environment without persisting to disk
    docker_cmd.extend(_docker_env_args())

    # The docker client's environment is not the container's environment, so the
    # minted run context is also injected into the container itself.
    docker_cmd.extend(_run_context_env_args(run_id, parent_run_id))

    # Add custom extra environment variables if provided
    if env_vars:
        for k, v in env_vars.items():
            docker_cmd.extend(["-e", f"{k}={v}"])

    docker_cmd.extend([image, "sh", "-c", command])

    try:
        res = _run_child_with_run_lifecycle(
            docker_cmd,
            project=_ambient_project_id(),
            task_id=None,
            role=_RUN_ROLE,
            attempt=_DEFAULT_ATTEMPT,
            timeout=timeout,
            workspace=abs_workspace,
            pipeline=_RUN_PIPELINE,
            prompt=command,
            run_id=run_id,
        )
        out = []
        if res.stdout:
            out.append(f"STDOUT:\n{res.stdout.strip()}")
        if res.stderr:
            out.append(f"STDERR:\n{res.stderr.strip()}")
        out.append(f"EXIT CODE: {res.returncode}")
        return "\n\n".join(out)
    except subprocess.TimeoutExpired:
        return f"Error: Docker command timed out after {timeout} seconds."
    except Exception as e:
        return f"Error executing docker command: {str(e)}"
