"""Lifecycle tests for launcher-owned child runs (ADR 0001, task-007).

Both launchers - ``src/cli/orchestrator_runner.py`` and
``src/tools/docker_tools.py`` - wrap every child spawn they own in a run
lifecycle: mint a run id, inject ``AGENTIC_RUN_ID`` / ``AGENTIC_PARENT_RUN_ID``
into the child environment while leaving ``TRACEPARENT`` and every inherited
variable alone, create a ``running`` row with the child pid before waiting, and
close the row with the terminal status the child's outcome earns.

Everything here runs against a real ``RunStore(SqliteStore(":memory:"))`` wired
into each module's ``_resolve_run_store`` seam, so no test touches
``db/agentic.db``. Children are real, short-lived ``sys.executable -c``
processes: exit 0, exit non-zero, a self-inflicted ``SIGKILL`` for a negative
return code, and ``time.sleep`` for the timeout path. ``docker`` is not
available, so ``docker_exec`` is exercised with the lifecycle helper replaced by
a recorder that captures the assembled command.
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import cli.orchestrator_runner as orchestrator_runner  # noqa: E402
import tools.docker_tools as docker_tools  # noqa: E402
from runtime.run_context import (  # noqa: E402
    ENV_PARENT_RUN_ID,
    ENV_RUN_ID,
    RUN_ID_PATTERN,
)
from runtime.run_recorder import safe_finish_run  # noqa: E402
from storage.run_store import (  # noqa: E402
    ROLE_VALUES,
    RUN_STATUS_CANCELLED,
    RUN_STATUS_FAILED,
    RUN_STATUS_RUNNING,
    RUN_STATUS_SUCCEEDED,
    RunStore,
)
from storage.sqlite import SqliteStore  # noqa: E402

#: A syntactically valid run id used as an ambient (parent) context.
PARENT_RUN_ID = "run_" + "b" * 32

#: A W3C trace parent in the shape ``src/logger/tracer.py`` produces.
TRACEPARENT = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"

#: The repository root, which ``run_orchestrator_stream`` uses as its cwd.
REPO_ROOT = Path(__file__).resolve().parent.parent

#: Captured before any fixture replaces the seam, so the degradation test can
#: exercise the real ``_resolve_run_store``.
_REAL_RESOLVE_ORCHESTRATOR_STORE = orchestrator_runner._resolve_run_store
_REAL_RESOLVE_DOCKER_STORE = docker_tools._resolve_run_store


# -- doubles --------------------------------------------------------------


class _NotATty:
    """Stdin stand-in that is not a terminal, so the launcher just waits."""

    def isatty(self) -> bool:
        return False


class _FakeTerminalStdin:
    """Stdin stand-in that claims to be a terminal with a real fd."""

    def isatty(self) -> bool:
        return True

    def fileno(self) -> int:
        return 0


class _BrokenStore:
    """Duck-typed ``RunStore`` whose every write fails loudly."""

    def __init__(self) -> None:
        self.calls: List[str] = []

    def create_run(self, *args: Any, **kwargs: Any) -> str:
        self.calls.append("create_run")
        raise RuntimeError("registry unavailable")

    def close_run(self, *args: Any, **kwargs: Any) -> bool:
        self.calls.append("close_run")
        raise RuntimeError("registry unavailable")


# -- fixtures and helpers -------------------------------------------------


@pytest.fixture(autouse=True)
def _clean_run_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test without an ambient run context or project."""
    for key in (ENV_RUN_ID, ENV_PARENT_RUN_ID, "AGENTIC_PROJECT_ID"):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture(autouse=True)
def run_store(monkeypatch: pytest.MonkeyPatch) -> RunStore:
    """Wire a real in-memory registry into both launcher seams."""
    store = RunStore(SqliteStore(":memory:"))
    monkeypatch.setattr(orchestrator_runner, "_resolve_run_store", lambda: store)
    monkeypatch.setattr(docker_tools, "_resolve_run_store", lambda: store)
    return store


def _python(code: str) -> List[str]:
    """Build a ``sys.executable -c`` command from an indented source string."""
    return [sys.executable, "-c", textwrap.dedent(code).strip()]


def _only_row(store: RunStore) -> Dict[str, Any]:
    """Return the single run row in the store, asserting there is exactly one."""
    rows = store.list_runs()
    assert len(rows) == 1, rows
    return rows[0]


def _invoke_docker_exec(tmp_path: Path, **overrides: Any) -> str:
    """Call the docker tool with the documented defaults plus overrides."""
    payload: Dict[str, Any] = {
        "image": "agentic-pdm:latest",
        "command": "echo hi",
        "workspace_path": str(tmp_path),
    }
    payload.update(overrides)
    return docker_tools.docker_exec.invoke(payload)


# -- role / pipeline constants -------------------------------------------


def test_run_role_constants_are_members_of_role_values() -> None:
    assert orchestrator_runner._RUN_ROLE in ROLE_VALUES
    assert orchestrator_runner._RUN_ROLE == "orchestrator"
    assert orchestrator_runner._RUN_PIPELINE == "orchestrator"

    assert docker_tools._RUN_ROLE in ROLE_VALUES
    assert docker_tools._RUN_ROLE == "other"
    assert docker_tools._RUN_PIPELINE is None


# -- orchestrator helper: row shape --------------------------------------


def test_orchestrator_helper_records_the_child_pid_and_closes_a_success(
    run_store: RunStore,
) -> None:
    child = _python(
        """
        import os
        print(os.getpid())
        print(os.environ["AGENTIC_RUN_ID"])
        """
    )

    result = orchestrator_runner._run_child_with_run_lifecycle(
        child,
        project="demo",
        task_id="task-007",
        role=orchestrator_runner._RUN_ROLE,
        pipeline=orchestrator_runner._RUN_PIPELINE,
        attempt=1,
        cwd=REPO_ROOT,
        workspace="/tmp/workspace",
        branch="task/demo/task-007",
        model="deepseek-chat",
        prompt="do the thing",
    )

    pid_text, run_id = result.stdout.split()
    assert result.returncode == 0
    assert RUN_ID_PATTERN.match(run_id) is not None
    row = run_store.get_run(run_id)
    assert row is not None
    assert row["pid"] == int(pid_text)
    assert row["status"] == RUN_STATUS_SUCCEEDED
    assert row["ended_at"] is not None
    assert row["role"] == "orchestrator"
    assert row["pipeline"] == "orchestrator"
    assert row["task_id"] == "task-007"
    assert row["attempt"] == 1
    assert row["parent_run_id"] is None
    assert row["project"] == "demo"
    assert row["workspace"] == "/tmp/workspace"
    assert row["branch"] == "task/demo/task-007"
    assert row["model"] == "deepseek-chat"
    assert row["prompt"] == "do the thing"
    assert row["host"] == socket.gethostname()
    assert row["error"] is None


def test_run_row_carries_the_child_pid_before_the_launcher_waits(
    run_store: RunStore,
) -> None:
    """The row exists, ``running``, with a live child pid, while the child runs."""
    child = _python(
        """
        import time
        time.sleep(1.5)
        """
    )
    outcome: Dict[str, Any] = {}

    def _launch() -> None:
        outcome["result"] = orchestrator_runner._run_child_with_run_lifecycle(
            child,
            project="demo",
            task_id="task-007",
            role=orchestrator_runner._RUN_ROLE,
            pipeline=orchestrator_runner._RUN_PIPELINE,
        )

    launcher = threading.Thread(target=_launch)
    launcher.start()
    deadline = time.monotonic() + 15
    row: Optional[Dict[str, Any]] = None
    while time.monotonic() < deadline:
        rows = run_store.list_runs()
        if rows:
            row = rows[0]
            break
        time.sleep(0.02)
    launcher.join(timeout=20)

    assert row is not None
    assert row["status"] == RUN_STATUS_RUNNING
    assert row["ended_at"] is None
    assert row["pid"] is not None
    assert row["task_id"] == "task-007"
    assert row["role"] == "orchestrator"
    assert row["parent_run_id"] is None
    # The pid recorded is a real, live process while the launcher waits.
    assert outcome["result"].returncode == 0
    final = run_store.get_run(row["run_id"])
    assert final is not None
    assert final["pid"] == row["pid"]
    assert final["status"] == RUN_STATUS_SUCCEEDED
    assert final["ended_at"] is not None


# -- environment propagation ---------------------------------------------


def test_child_env_carries_run_context_and_preserves_traceparent(
    run_store: RunStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENV_RUN_ID, PARENT_RUN_ID)
    monkeypatch.setenv("TRACEPARENT", TRACEPARENT)
    monkeypatch.setenv("INHERITED_MARKER", "keep-me")
    env = dict(os.environ)
    before = dict(env)
    child = _python(
        """
        import json, os
        keys = [
            "AGENTIC_RUN_ID",
            "AGENTIC_PARENT_RUN_ID",
            "TRACEPARENT",
            "INHERITED_MARKER",
        ]
        print(json.dumps({key: os.environ.get(key) for key in keys}))
        """
    )

    result = orchestrator_runner._run_child_with_run_lifecycle(
        child,
        project="demo",
        task_id=None,
        role=orchestrator_runner._RUN_ROLE,
        pipeline=orchestrator_runner._RUN_PIPELINE,
        env=env,
    )

    seen = json.loads(result.stdout)
    run_id = seen["AGENTIC_RUN_ID"]
    assert RUN_ID_PATTERN.match(run_id) is not None
    assert run_id != PARENT_RUN_ID
    assert seen["AGENTIC_PARENT_RUN_ID"] == PARENT_RUN_ID
    assert seen["TRACEPARENT"] == TRACEPARENT
    assert seen["INHERITED_MARKER"] == "keep-me"

    row = run_store.get_run(run_id)
    assert row is not None
    assert row["parent_run_id"] == PARENT_RUN_ID
    assert row["status"] == RUN_STATUS_SUCCEEDED

    # Neither the caller's mapping nor the launcher's own environment moved.
    assert env == before
    assert os.environ["TRACEPARENT"] == TRACEPARENT
    assert os.environ[ENV_RUN_ID] == PARENT_RUN_ID


def test_child_without_a_run_context_gets_no_parent_run_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_PARENT_RUN_ID, PARENT_RUN_ID)
    child = orchestrator_runner._prepare_child_run(dict(os.environ))

    assert child.run_id != PARENT_RUN_ID
    assert child.parent_run_id is None
    assert child.env[ENV_RUN_ID] == child.run_id
    assert ENV_PARENT_RUN_ID not in child.env


# -- terminal status mapping ---------------------------------------------


def test_nonzero_exit_closes_failed_with_the_captured_stderr(run_store: RunStore) -> None:
    child = _python(
        """
        import sys
        print("progress line")
        print("boom", file=sys.stderr)
        sys.exit(3)
        """
    )

    result = orchestrator_runner._run_child_with_run_lifecycle(
        child,
        project="demo",
        task_id="task-007",
        role=orchestrator_runner._RUN_ROLE,
        pipeline=orchestrator_runner._RUN_PIPELINE,
    )

    assert result.returncode == 3
    assert result.stdout.strip() == "progress line"
    assert result.stderr.strip() == "boom"
    row = _only_row(run_store)
    assert row["status"] == RUN_STATUS_FAILED
    assert row["ended_at"] is not None
    assert "boom" in row["error"]
    assert "3" in row["error"]


def test_signal_killed_child_closes_cancelled_with_signal_info(run_store: RunStore) -> None:
    child = _python(
        """
        import os, signal
        os.kill(os.getpid(), signal.SIGKILL)
        """
    )

    result = orchestrator_runner._run_child_with_run_lifecycle(
        child,
        project="demo",
        task_id="task-007",
        role=orchestrator_runner._RUN_ROLE,
        pipeline=orchestrator_runner._RUN_PIPELINE,
    )

    assert result.returncode == -signal.SIGKILL
    row = _only_row(run_store)
    assert row["status"] == RUN_STATUS_CANCELLED
    assert "SIGKILL" in row["error"]
    assert str(int(signal.SIGKILL)) in row["error"]
    assert row["ended_at"] is not None


def test_timeout_kills_the_child_closes_cancelled_and_reraises(run_store: RunStore) -> None:
    child = _python(
        """
        import time
        time.sleep(30)
        """
    )
    started = time.monotonic()

    with pytest.raises(subprocess.TimeoutExpired):
        orchestrator_runner._run_child_with_run_lifecycle(
            child,
            project="demo",
            task_id="task-007",
            role=orchestrator_runner._RUN_ROLE,
            pipeline=orchestrator_runner._RUN_PIPELINE,
            timeout=0.5,
        )

    assert time.monotonic() - started < 20
    row = _only_row(run_store)
    assert row["status"] == RUN_STATUS_CANCELLED
    assert row["ended_at"] is not None
    assert row["pid"] is not None
    assert "timed out" in row["error"]
    assert "0.5" in row["error"]
    with pytest.raises(ProcessLookupError):
        os.kill(int(row["pid"]), 0)


# -- recorder failure isolation ------------------------------------------


def test_recorder_failures_never_change_the_child_outcome(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    store = _BrokenStore()
    monkeypatch.setattr(orchestrator_runner, "_resolve_run_store", lambda: store)
    child = _python(
        """
        import sys
        print("out-line")
        print("err-line", file=sys.stderr)
        sys.exit(2)
        """
    )

    with caplog.at_level(logging.WARNING):
        result = orchestrator_runner._run_child_with_run_lifecycle(
            child,
            project="demo",
            task_id="task-007",
            role=orchestrator_runner._RUN_ROLE,
            pipeline=orchestrator_runner._RUN_PIPELINE,
        )

    assert result.returncode == 2
    assert result.stdout.strip() == "out-line"
    assert result.stderr.strip() == "err-line"
    assert store.calls == ["create_run", "close_run"]
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 2


def test_close_failure_leaves_the_row_running_and_the_child_intact(
    run_store: RunStore,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def _boom(*args: Any, **kwargs: Any) -> bool:
        raise RuntimeError("registry unavailable")

    monkeypatch.setattr(run_store, "close_run", _boom)
    child = _python(
        """
        import sys
        print("out-line")
        print("err-line", file=sys.stderr)
        sys.exit(1)
        """
    )

    with caplog.at_level(logging.WARNING):
        result = orchestrator_runner._run_child_with_run_lifecycle(
            child,
            project="demo",
            task_id="task-007",
            role=orchestrator_runner._RUN_ROLE,
            pipeline=orchestrator_runner._RUN_PIPELINE,
        )

    assert result.returncode == 1
    assert result.stdout.strip() == "out-line"
    assert result.stderr.strip() == "err-line"
    row = _only_row(run_store)
    assert row["status"] == RUN_STATUS_RUNNING
    assert row["pid"] is not None
    assert row["ended_at"] is None
    assert [record for record in caplog.records if record.levelno == logging.WARNING]


def test_unavailable_run_store_degrades_to_no_run_rows(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("no database")

    monkeypatch.setattr(
        orchestrator_runner, "_resolve_run_store", _REAL_RESOLVE_ORCHESTRATOR_STORE
    )
    monkeypatch.setattr(orchestrator_runner, "SqliteStore", _boom)
    child = _python('print("ok")')

    with caplog.at_level(logging.WARNING):
        result = orchestrator_runner._run_child_with_run_lifecycle(
            child,
            project="demo",
            task_id=None,
            role=orchestrator_runner._RUN_ROLE,
            pipeline=orchestrator_runner._RUN_PIPELINE,
        )

    assert result.returncode == 0
    assert result.stdout.strip() == "ok"
    assert any(
        "run registry unavailable" in record.getMessage() for record in caplog.records
    )


def test_docker_store_unavailable_degrades_to_no_run_rows(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("no database")

    monkeypatch.setattr(docker_tools, "_resolve_run_store", _REAL_RESOLVE_DOCKER_STORE)
    monkeypatch.setattr(docker_tools, "SqliteStore", _boom)
    child = _python('print("ok")')

    with caplog.at_level(logging.WARNING):
        result = docker_tools._run_child_with_run_lifecycle(
            child,
            project="agentic",
            task_id=None,
            role=docker_tools._RUN_ROLE,
        )

    assert result.returncode == 0
    assert result.stdout.strip() == "ok"
    assert any(
        "run registry unavailable" in record.getMessage() for record in caplog.records
    )


# -- idempotent close and skipped close ----------------------------------


def test_close_happens_once_and_a_second_close_is_a_noop(run_store: RunStore) -> None:
    child = orchestrator_runner._prepare_child_run()
    orchestrator_runner._open_run_row(
        child,
        pid=os.getpid(),
        project="demo",
        task_id="task-007",
        role=orchestrator_runner._RUN_ROLE,
        attempt=1,
        pipeline=orchestrator_runner._RUN_PIPELINE,
    )
    opened = run_store.get_run(child.run_id)
    assert opened is not None
    assert opened["status"] == RUN_STATUS_RUNNING

    assert orchestrator_runner._close_run_row(
        child, status=RUN_STATUS_FAILED, error="first close"
    ) is True
    closed = run_store.get_run(child.run_id)
    assert closed is not None
    assert closed["status"] == RUN_STATUS_FAILED
    assert closed["error"] == "first close"
    assert closed["ended_at"] is not None

    assert orchestrator_runner._close_run_row(
        child, status=RUN_STATUS_SUCCEEDED, error="second close"
    ) is False
    assert run_store.get_run(child.run_id) == closed

    # RunStore's own idempotency backs the guard up if it is ever bypassed.
    assert (
        safe_finish_run(run_store, child.run_id, RUN_STATUS_SUCCEEDED, "third close")
        is False
    )
    assert run_store.get_run(child.run_id) == closed


def test_row_whose_close_is_skipped_stays_running_with_the_child_pid(
    run_store: RunStore,
) -> None:
    child = orchestrator_runner._prepare_child_run()
    proc = subprocess.Popen(
        [sys.executable, "-c", "pass"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=child.env,
    )
    orchestrator_runner._open_run_row(
        child,
        pid=proc.pid,
        project="demo",
        task_id="task-007",
        role=orchestrator_runner._RUN_ROLE,
        attempt=1,
        pipeline=orchestrator_runner._RUN_PIPELINE,
    )
    proc.communicate()

    # The launcher's close path never ran (as when the launcher itself dies).
    row = run_store.get_run(child.run_id)
    assert row is not None
    assert row["status"] == RUN_STATUS_RUNNING
    assert row["pid"] == proc.pid
    assert row["ended_at"] is None
    assert row["error"] is None

    # The dead child pid is what lets stale detection identify the row later.
    lookup = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=1)
    stale = run_store.find_stale_runs(now=lookup, threshold_seconds=0)
    assert [record.run_id for record in stale] == [child.run_id]


# -- docker helper --------------------------------------------------------


def test_docker_helper_records_role_other_and_no_pipeline(run_store: RunStore) -> None:
    child = _python(
        """
        import os
        print(os.getpid())
        print(os.environ["AGENTIC_RUN_ID"])
        """
    )

    result = docker_tools._run_child_with_run_lifecycle(
        child,
        project="agentic",
        task_id=None,
        role=docker_tools._RUN_ROLE,
        workspace="/tmp/workspace",
        prompt="echo hi",
    )

    pid_text, run_id = result.stdout.split()
    row = run_store.get_run(run_id)
    assert row is not None
    assert row["pid"] == int(pid_text)
    assert row["role"] == "other"
    assert row["pipeline"] is None
    assert row["task_id"] is None
    assert row["attempt"] == 1
    assert row["status"] == RUN_STATUS_SUCCEEDED
    assert row["project"] == "agentic"
    assert row["workspace"] == "/tmp/workspace"
    assert row["branch"] is None
    assert row["model"] is None
    assert row["prompt"] == "echo hi"
    assert row["host"] == socket.gethostname()


@pytest.mark.parametrize(
    ("code", "returncode", "expected_status"),
    [
        ("pass", 0, RUN_STATUS_SUCCEEDED),
        ("import sys; sys.exit(4)", 4, RUN_STATUS_FAILED),
        (
            "import os, signal; os.kill(os.getpid(), signal.SIGTERM)",
            -signal.SIGTERM,
            RUN_STATUS_CANCELLED,
        ),
    ],
)
def test_docker_helper_closes_with_the_expected_status(
    run_store: RunStore, code: str, returncode: int, expected_status: str
) -> None:
    result = docker_tools._run_child_with_run_lifecycle(
        _python(code),
        project="agentic",
        task_id=None,
        role=docker_tools._RUN_ROLE,
    )

    assert result.returncode == returncode
    row = _only_row(run_store)
    assert row["status"] == expected_status
    assert row["ended_at"] is not None


def test_docker_helper_timeout_closes_cancelled_and_reraises(run_store: RunStore) -> None:
    with pytest.raises(subprocess.TimeoutExpired):
        docker_tools._run_child_with_run_lifecycle(
            _python(
                """
                import time
                time.sleep(30)
                """
            ),
            project="agentic",
            task_id=None,
            role=docker_tools._RUN_ROLE,
            timeout=0.5,
        )

    row = _only_row(run_store)
    assert row["status"] == RUN_STATUS_CANCELLED
    assert "timed out after 0.5 seconds" in row["error"]


def test_docker_helper_child_env_preserves_traceparent_and_links_the_parent(
    run_store: RunStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENV_RUN_ID, PARENT_RUN_ID)
    monkeypatch.setenv("TRACEPARENT", TRACEPARENT)
    child = _python(
        """
        import json, os
        keys = ["AGENTIC_RUN_ID", "AGENTIC_PARENT_RUN_ID", "TRACEPARENT"]
        print(json.dumps({key: os.environ.get(key) for key in keys}))
        """
    )

    result = docker_tools._run_child_with_run_lifecycle(
        child,
        project="agentic",
        task_id=None,
        role=docker_tools._RUN_ROLE,
    )

    seen = json.loads(result.stdout)
    run_id = seen["AGENTIC_RUN_ID"]
    assert run_id != PARENT_RUN_ID
    assert seen["AGENTIC_PARENT_RUN_ID"] == PARENT_RUN_ID
    assert seen["TRACEPARENT"] == TRACEPARENT
    row = run_store.get_run(run_id)
    assert row is not None
    assert row["parent_run_id"] == PARENT_RUN_ID
    assert row["status"] == RUN_STATUS_SUCCEEDED


def test_docker_helper_accepts_a_pre_minted_run_id(run_store: RunStore) -> None:
    preminted = "run_" + "c" * 32
    child = _python('import os; print(os.environ["AGENTIC_RUN_ID"])')

    result = docker_tools._run_child_with_run_lifecycle(
        child,
        project="agentic",
        task_id=None,
        role=docker_tools._RUN_ROLE,
        run_id=preminted,
    )

    assert result.stdout.strip() == preminted
    row = run_store.get_run(preminted)
    assert row is not None
    assert row["run_id"] == preminted
    assert _only_row(run_store)["run_id"] == preminted


# -- docker container env args -------------------------------------------


def test_docker_env_args_forward_traceparent_and_the_run_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TRACEPARENT", TRACEPARENT)
    monkeypatch.setenv(ENV_RUN_ID, "run_" + "a" * 32)
    monkeypatch.setenv(ENV_PARENT_RUN_ID, PARENT_RUN_ID)

    args = docker_tools._docker_env_args()

    assert args[0::2] == ["-e"] * len(args[0::2])
    assert f"TRACEPARENT={TRACEPARENT}" in args
    assert f"{ENV_RUN_ID}={'run_' + 'a' * 32}" in args
    assert f"{ENV_PARENT_RUN_ID}={PARENT_RUN_ID}" in args


def test_run_context_env_args_put_the_minted_ids_inside_the_container() -> None:
    run_id = "run_" + "d" * 32

    assert docker_tools._run_context_env_args(run_id, PARENT_RUN_ID) == [
        "-e",
        f"{ENV_RUN_ID}={run_id}",
        "-e",
        f"{ENV_PARENT_RUN_ID}={PARENT_RUN_ID}",
    ]
    assert docker_tools._run_context_env_args(run_id, None) == [
        "-e",
        f"{ENV_RUN_ID}={run_id}",
    ]


def test_docker_exec_passes_the_minted_run_context_into_the_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: Dict[str, Any] = {}

    def _fake_launcher(command: List[str], **kwargs: Any) -> subprocess.CompletedProcess:
        captured["command"] = list(command)
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(list(command), 0, "container out", None)

    monkeypatch.setattr(docker_tools, "_run_child_with_run_lifecycle", _fake_launcher)
    monkeypatch.setenv("AGENTIC_PROJECT_ID", "agentic")
    monkeypatch.setenv(ENV_RUN_ID, PARENT_RUN_ID)

    output = _invoke_docker_exec(tmp_path, timeout=12, repo_root=str(tmp_path))

    assert "STDOUT:\ncontainer out" in output
    assert "EXIT CODE: 0" in output
    command = captured["command"]
    kwargs = captured["kwargs"]
    run_id = kwargs["run_id"]
    assert RUN_ID_PATTERN.match(run_id) is not None
    assert run_id != PARENT_RUN_ID

    # The minted ids reach the container as -e args, after anything forwarded
    # from the client's own environment.
    indexed = [
        (index, part)
        for index, part in enumerate(command)
        if part.startswith(f"{ENV_RUN_ID}=") or part.startswith(f"{ENV_PARENT_RUN_ID}=")
    ]
    assert indexed[-2][1] == f"{ENV_RUN_ID}={run_id}"
    assert indexed[-1][1] == f"{ENV_PARENT_RUN_ID}={PARENT_RUN_ID}"
    for index, _ in indexed[-2:]:
        assert command[index - 1] == "-e"
    assert command[-4:] == ["agentic-pdm:latest", "sh", "-c", "echo hi"]

    assert kwargs["role"] == docker_tools._RUN_ROLE
    assert kwargs["pipeline"] is None
    assert kwargs["project"] == "agentic"
    assert kwargs["task_id"] is None
    assert kwargs["attempt"] == 1
    assert kwargs["timeout"] == 12
    assert kwargs["workspace"] == str(tmp_path.resolve())
    assert kwargs["prompt"] == "echo hi"


def test_docker_exec_without_an_ambient_project_leaves_project_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: Dict[str, Any] = {}

    def _fake_launcher(command: List[str], **kwargs: Any) -> subprocess.CompletedProcess:
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(list(command), 0, "out", None)

    monkeypatch.setattr(docker_tools, "_run_child_with_run_lifecycle", _fake_launcher)

    _invoke_docker_exec(tmp_path)

    assert captured["kwargs"]["project"] is None


def test_docker_exec_preserves_the_timeout_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _timeout(command: List[str], **kwargs: Any) -> subprocess.CompletedProcess:
        raise subprocess.TimeoutExpired(command, kwargs.get("timeout"))

    monkeypatch.setattr(docker_tools, "_run_child_with_run_lifecycle", _timeout)

    output = _invoke_docker_exec(tmp_path, timeout=12)

    assert output == "Error: Docker command timed out after 12 seconds."


def test_docker_exec_preserves_the_generic_error_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _boom(command: List[str], **kwargs: Any) -> subprocess.CompletedProcess:
        raise RuntimeError("docker exploded")

    monkeypatch.setattr(docker_tools, "_run_child_with_run_lifecycle", _boom)

    output = _invoke_docker_exec(tmp_path)

    assert output == "Error executing docker command: docker exploded"


# -- orchestrator streaming path -----------------------------------------


def test_run_orchestrator_stream_creates_and_closes_the_run_row(
    run_store: RunStore,
) -> None:
    streamed: List[str] = []
    child = _python(
        """
        print("line1")
        print("line2")
        """
    )

    result = orchestrator_runner.run_orchestrator_stream(
        "demo",
        "hello orchestrator",
        write=streamed.append,
        command=child,
        stdin=_NotATty(),
    )

    assert result.returncode == 0
    assert result.interrupted is False
    assert result.output == "line1\nline2"
    assert streamed == ["line1", "line2"]
    row = _only_row(run_store)
    assert row["status"] == RUN_STATUS_SUCCEEDED
    assert row["role"] == "orchestrator"
    assert row["pipeline"] == "orchestrator"
    assert row["project"] == "demo"
    assert row["prompt"] == "hello orchestrator"
    assert row["workspace"] == str(REPO_ROOT)
    assert row["pid"] is not None
    assert row["ended_at"] is not None
    assert row["task_id"] is None
    assert row["attempt"] == 1


def test_run_orchestrator_stream_writes_the_prompt_to_the_child(
    run_store: RunStore,
) -> None:
    child = _python(
        """
        import sys
        print(sys.stdin.read().strip())
        """
    )

    result = orchestrator_runner.run_orchestrator_stream(
        "demo",
        "hello orchestrator",
        write=lambda _: None,
        command=child,
        stdin=_NotATty(),
    )

    assert result.output == "hello orchestrator"
    assert _only_row(run_store)["status"] == RUN_STATUS_SUCCEEDED


def test_run_orchestrator_stream_closes_failed_with_the_merged_output(
    run_store: RunStore,
) -> None:
    child = _python(
        """
        import sys
        print("last words", file=sys.stderr)
        sys.exit(5)
        """
    )

    result = orchestrator_runner.run_orchestrator_stream(
        "demo",
        "",
        write=lambda _: None,
        command=child,
        stdin=_NotATty(),
    )

    assert result.returncode == 5
    assert result.output == "last words"
    row = _only_row(run_store)
    assert row["status"] == RUN_STATUS_FAILED
    assert "last words" in row["error"]


def test_run_orchestrator_stream_interrupt_outranks_a_zero_returncode(
    run_store: RunStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        orchestrator_runner, "_monitor_escape", lambda stdin_fd, proc: True
    )
    monkeypatch.setattr(orchestrator_runner, "_interrupt_process", lambda proc: None)
    child = _python('print("done")')

    result = orchestrator_runner.run_orchestrator_stream(
        "demo",
        "",
        write=lambda _: None,
        command=child,
        stdin=_FakeTerminalStdin(),
    )

    assert result.returncode == 0
    assert result.interrupted is True
    row = _only_row(run_store)
    assert row["status"] == RUN_STATUS_CANCELLED
    assert "interrupted" in row["error"]
    assert row["ended_at"] is not None


def test_run_orchestrator_stream_interrupt_cancels_a_running_child(
    run_store: RunStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        orchestrator_runner, "_monitor_escape", lambda stdin_fd, proc: True
    )
    child = _python(
        """
        import time
        time.sleep(30)
        """
    )
    started = time.monotonic()

    result = orchestrator_runner.run_orchestrator_stream(
        "demo",
        "",
        write=lambda _: None,
        command=child,
        stdin=_FakeTerminalStdin(),
    )

    assert time.monotonic() - started < 20
    assert result.interrupted is True
    assert result.returncode is not None and result.returncode != 0
    row = _only_row(run_store)
    assert row["status"] == RUN_STATUS_CANCELLED
    assert "interrupted" in row["error"]
