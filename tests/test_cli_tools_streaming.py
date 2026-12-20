"""Streaming tests for ``src/tools/cli_tools.py::_run_command`` (ADR 0001, task-008).

``_run_command`` used to shell out through ``subprocess.run(capture_output=True)``
and only see a child's output once the child had exited. It now spawns the child
with ``Popen``, drains each pipe on its own reader thread, and - when the
process has a run context (``AGENTIC_RUN_ID``) - records the streamed lines in
``run_events`` through the recorder facade.

What this file locks down:

* **Behaviour preservation.** The returned text (``exit_code``, ``stdout`` /
  ``stderr`` blocks, ``(no output)``), the ``_truncate_output`` 20,000-character
  limit, the timeout message and the ``failed to run`` message are byte-for-byte
  what the previous implementation returned. That implementation is kept here as
  ``_reference_run_command`` and used as the oracle.
* **No deadlock.** A child writing hundreds of kilobytes to stdout and stderr
  concurrently completes, a child that exits without reading a large stdin does
  not hang, and no ``cli-tools-*`` helper thread survives the call.
* **The stream-to-event mapping** of ``docs/decisions/0001``: ``tool_call`` at
  spawn, one ``tool_result`` per non-empty line carrying ``stream`` and ``line``,
  blank lines skipped, at most ``MAX_STREAM_EVENTS_PER_COMMAND`` line events per
  command, one final aggregate ``tool_result`` with ``exit_code``,
  ``duration_ms``, ``truncated`` and ``dropped_lines``.
* **No run context, no registry work.** Not one recorder call, and the
  ``_resolve_run_store`` seam is never touched.

Children are real, short-lived ``sys.executable -c`` processes. Registry
assertions read back a real ``RunStore(SqliteStore(":memory:"))`` wired into the
module seam, so no test touches ``db/agentic.db``. The run context is driven
through the environment because ``get_current_run_id`` is imported by name.
"""

from __future__ import annotations

import inspect
import json
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import tools.cli_tools as cli_tools  # noqa: E402
from runtime.run_context import (  # noqa: E402
    ENV_PARENT_RUN_ID,
    ENV_RUN_ID,
    get_current_run_id,
    new_run_id,
)
from storage.run_store import RunStore  # noqa: E402
from storage.sqlite import SqliteStore  # noqa: E402
from tools.cli_tools import build_cli_tools  # noqa: E402

#: Name prefix of every helper thread ``_run_command`` starts.
_HELPER_THREAD_PREFIX = "cli-tools-"


# -- fixtures and helpers -------------------------------------------------


@pytest.fixture(autouse=True)
def _clean_run_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test without an ambient run context."""
    for key in (ENV_RUN_ID, ENV_PARENT_RUN_ID):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def run_store(monkeypatch: pytest.MonkeyPatch) -> RunStore:
    """Wire a real in-memory registry into the module's store seam."""
    store = RunStore(SqliteStore(":memory:"))
    monkeypatch.setattr(cli_tools, "_resolve_run_store", lambda: store)
    return store


def _activate_run(monkeypatch: pytest.MonkeyPatch, store: RunStore) -> str:
    """Create a run row, publish its id in the environment, return it."""
    run_id = new_run_id()
    store.create_run(run_id=run_id, role="worker")
    monkeypatch.setenv(ENV_RUN_ID, run_id)
    return run_id


def _python(code: str) -> List[str]:
    """Build a ``sys.executable -c`` command from an indented source string."""
    return [sys.executable, "-c", textwrap.dedent(code).strip()]


def _reference_run_command(
    command: Sequence[str],
    stdin_text: str,
    cwd: Path,
    timeout: float,
) -> str:
    """The pre-task-008 ``subprocess.run`` implementation, kept as the oracle."""
    try:
        proc = subprocess.run(
            list(command),
            input=stdin_text,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return f"timed out after {timeout:g}s: {' '.join(command)}"
    except OSError as exc:
        return f"failed to run {' '.join(command)}: {exc}"

    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    lines = [f"exit_code: {proc.returncode}"]
    if stdout:
        lines.append(f"stdout:\n{stdout}")
    if stderr:
        lines.append(f"stderr:\n{stderr}")
    if not stdout and not stderr:
        lines.append("(no output)")
    return "\n".join(lines)


def _live_helper_threads() -> List[str]:
    return [
        thread.name
        for thread in threading.enumerate()
        if thread.name.startswith(_HELPER_THREAD_PREFIX)
    ]


def _events(store: RunStore, run_id: str) -> List[Dict[str, Any]]:
    """Read one run's events back, with each payload decoded."""
    return [
        {
            "seq": row["seq"],
            "kind": row["kind"],
            "payload": json.loads(row["payload_json"]),
        }
        for row in store.list_events(run_id)
    ]


def _line_events(events: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The streamed per-line ``tool_result`` events, in ``seq`` order."""
    return [
        event
        for event in events
        if event["kind"] == "tool_result"
        and event["payload"]["stream"] in ("stdout", "stderr")
    ]


def _stream_pairs(events: Sequence[Dict[str, Any]]) -> List[Tuple[str, str]]:
    return [
        (event["payload"]["stream"], event["payload"]["line"])
        for event in _line_events(events)
    ]


# -- behaviour preservation ----------------------------------------------


@pytest.mark.parametrize(
    "code,stdin_text",
    [
        pytest.param("print('hello stdout')", "", id="stdout-only"),
        pytest.param(
            "import sys; sys.stderr.write('hello stderr\\n')", "", id="stderr-only"
        ),
        pytest.param(
            "import sys\n"
            "print('one')\n"
            "sys.stderr.write('two\\n')\n"
            "print('three')",
            "",
            id="interleaved",
        ),
        pytest.param(
            "import sys\n"
            "print('before')\n"
            "sys.stderr.write('boom\\n')\n"
            "sys.exit(3)",
            "",
            id="non-zero-exit",
        ),
        pytest.param("pass", "", id="no-output"),
        pytest.param(
            "import sys\nprint('out')\nsys.stderr.write('err\\n')",
            "prompt on stdin",
            id="stdin-and-both-streams",
        ),
        pytest.param(
            "import sys\nprint('ignores stdin:', len(sys.stdin.read()))",
            "x" * 200_000,
            id="large-stdin",
        ),
        pytest.param(
            "print('exits without reading stdin')",
            "y" * 200_000,
            id="exits-without-reading-large-stdin",
        ),
    ],
)
def test_returned_text_matches_subprocess_run_oracle(
    code: str, stdin_text: str, tmp_path: Path
) -> None:
    command = _python(code)
    expected = _reference_run_command(command, stdin_text, tmp_path, 60.0)
    actual = cli_tools._run_command(command, stdin_text, tmp_path, 60.0)
    assert actual == expected
    assert _live_helper_threads() == []


def test_returned_text_matches_oracle_with_a_run_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run_store: RunStore
) -> None:
    _activate_run(monkeypatch, run_store)
    command = _python(
        "import sys\nprint('one')\nsys.stderr.write('two\\n')\nsys.exit(4)"
    )
    expected = _reference_run_command(command, "", tmp_path, 60.0)
    actual = cli_tools._run_command(command, "", tmp_path, 60.0)
    assert actual == expected
    assert actual.splitlines()[0] == "exit_code: 4"


def test_missing_executable_matches_oracle(tmp_path: Path) -> None:
    command = [str(tmp_path / "no-such-binary"), "arg"]
    expected = _reference_run_command(command, "", tmp_path, 60.0)
    actual = cli_tools._run_command(command, "", tmp_path, 60.0)
    assert actual == expected
    assert actual.startswith(f"failed to run {' '.join(command)}: ")


def test_output_over_twenty_thousand_chars_is_truncated_as_before(
    tmp_path: Path,
) -> None:
    command = _python("print('a' * 30000)")
    oracle_output = _reference_run_command(command, "", tmp_path, 60.0)
    assert len(oracle_output) > 20_000
    expected = cli_tools._truncate_output(oracle_output, 20_000)
    actual = cli_tools._truncate_output(
        cli_tools._run_command(command, "", tmp_path, 60.0), 20_000
    )
    assert actual == expected
    assert cli_tools.DEFAULT_MAX_OUTPUT_CHARS == 20_000
    omitted = len(oracle_output) - 20_000
    assert f"... [{omitted} character(s) omitted] ..." in actual


def test_record_stream_event_helper_writes_one_line_event_per_call(
    run_store: RunStore,
) -> None:
    run_id = new_run_id()
    run_store.create_run(run_id=run_id, role="worker")

    assert cli_tools._record_stream_event(run_id, "stdout", "hello\n") is True
    assert cli_tools._record_stream_event(run_id, "stderr", "   \n") is False
    assert cli_tools._record_stream_event(run_id, "stderr", "warn\n") is True

    events = _events(run_store, run_id)
    assert [event["kind"] for event in events] == ["tool_result", "tool_result"]
    assert _stream_pairs(events) == [("stdout", "hello"), ("stderr", "warn")]


def test_run_pipeline_tool_truncates_streamed_output_at_twenty_thousand_chars(
    tmp_path: Path,
) -> None:
    (tmp_path / "src" / "pipelines").mkdir(parents=True)
    script = tmp_path / "src" / "pipelines" / "task_groomer.py"
    script.write_text("print('b' * 30000)\n", encoding="utf-8")
    tools = {
        tool.name: tool
        for tool in build_cli_tools(
            root=tmp_path, pipelines=("task_groomer",), timeout=30.0
        )
    }

    result = tools["run_pipeline"].invoke(
        {"pipeline": "task_groomer", "project": "demo", "prompt": "go"}
    )

    oracle_command = [
        sys.executable,
        str(tmp_path.resolve() / "src" / "pipelines" / "task_groomer.py"),
        "--project",
        "demo",
    ]
    expected = cli_tools._truncate_output(
        _reference_run_command(oracle_command, "go", tmp_path, 30.0), 20_000
    )
    assert result == expected
    assert "character(s) omitted" in result


def test_run_command_signature_and_runner_contract_are_unchanged() -> None:
    parameters = inspect.signature(cli_tools._run_command).parameters
    assert list(parameters) == ["command", "stdin_text", "cwd", "timeout"]
    assert all(
        parameter.default is inspect.Parameter.empty
        for parameter in parameters.values()
    )


def test_injected_runner_still_receives_four_positional_arguments(
    tmp_path: Path,
) -> None:
    (tmp_path / "src" / "pipelines").mkdir(parents=True)
    script = tmp_path / "src" / "pipelines" / "task_groomer.py"
    script.write_text("", encoding="utf-8")
    calls: List[Tuple[List[str], str, Path, float]] = []

    def fake_runner(
        command: Sequence[str], stdin_text: str, cwd: Path, timeout: float
    ) -> str:
        calls.append((list(command), stdin_text, cwd, timeout))
        return "exit_code: 0"

    tools = {
        tool.name: tool
        for tool in build_cli_tools(
            root=tmp_path,
            pipelines=("task_groomer",),
            timeout=12.5,
            runner=fake_runner,
        )
    }

    assert (
        tools["run_pipeline"].invoke(
            {"pipeline": "task_groomer", "project": "demo", "prompt": "go"}
        )
        == "exit_code: 0"
    )
    assert len(calls) == 1
    assert calls[0][1] == "go"
    assert calls[0][2] == tmp_path.resolve()
    assert calls[0][3] == 12.5


# -- timeout semantics ---------------------------------------------------


def test_timeout_matches_oracle_and_leaves_no_helper_threads(tmp_path: Path) -> None:
    command = _python("import time; time.sleep(30)")
    expected = _reference_run_command(command, "", tmp_path, 0.4)
    actual = cli_tools._run_command(command, "", tmp_path, 0.4)
    assert actual == expected
    assert actual == f"timed out after 0.4s: {' '.join(command)}"
    assert _live_helper_threads() == []


def test_timeout_with_a_run_context_emits_the_final_event_and_joins_threads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run_store: RunStore
) -> None:
    run_id = _activate_run(monkeypatch, run_store)
    command = _python("import time; time.sleep(30)")

    started = time.monotonic()
    result = cli_tools._run_command(command, "", tmp_path, 0.5)
    elapsed = time.monotonic() - started

    assert result == f"timed out after 0.5s: {' '.join(command)}"
    assert elapsed < 20.0
    assert _live_helper_threads() == []
    events = _events(run_store, run_id)
    assert [event["kind"] for event in events] == ["tool_call", "tool_result"]
    payload = events[-1]["payload"]
    assert payload["stream"] is None
    assert payload["exit_code"] is not None and payload["exit_code"] < 0
    assert payload["stdout"] == "" and payload["stderr"] == ""
    assert payload["truncated"] is False
    assert payload["dropped_lines"] == 0


# -- deadlock avoidance --------------------------------------------------


def test_child_writing_large_volumes_to_both_streams_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run_store: RunStore
) -> None:
    run_id = _activate_run(monkeypatch, run_store)
    command = _python(
        """
        import sys, threading

        padding = "x" * 200

        def write(stream, tag):
            for index in range(2000):
                stream.write(f"{tag}{index:04d} {padding}\\n")
            stream.flush()

        threads = [
            threading.Thread(target=write, args=(sys.stdout, "out")),
            threading.Thread(target=write, args=(sys.stderr, "err")),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        """
    )

    results: Dict[str, str] = {}
    worker = threading.Thread(
        target=lambda: results.setdefault(
            "text", cli_tools._run_command(command, "", tmp_path, 120.0)
        ),
        daemon=True,
    )
    worker.start()
    worker.join(90.0)

    assert not worker.is_alive(), "reader threads deadlocked on the full pipes"
    text = results["text"]
    assert text.startswith("exit_code: 0\nstdout:\nout0000")
    assert "err0000" in text
    assert "out1999" in text and "err1999" in text
    assert _live_helper_threads() == []

    events = _events(run_store, run_id)
    line_events = _line_events(events)
    assert len(line_events) == cli_tools.MAX_STREAM_EVENTS_PER_COMMAND == 200
    assert events[0]["kind"] == "tool_call"
    assert events[-1]["kind"] == "tool_result"
    assert events[-1]["payload"]["dropped_lines"] == 4000 - 200
    assert events[-1]["payload"]["truncated"] is True


# -- stream-to-event mapping --------------------------------------------


def test_streamed_lines_are_recorded_when_a_run_context_is_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run_store: RunStore
) -> None:
    run_id = _activate_run(monkeypatch, run_store)
    command = _python(
        """
        import sys

        sys.stdout.write("first\\n")
        sys.stdout.write("\\n")
        sys.stderr.write("warn one\\n")
        sys.stdout.write("second\\n")
        """
    )

    result = cli_tools._run_command(command, "", tmp_path, 60.0)
    assert result == f"exit_code: 0\nstdout:\nfirst\n\nsecond\nstderr:\nwarn one"

    events = _events(run_store, run_id)
    assert [event["seq"] for event in events] == list(range(1, len(events) + 1))

    assert events[0]["kind"] == "tool_call"
    assert events[0]["payload"] == {
        "tool": "cli_tools",
        "command": " ".join(command),
        "args": command,
        "cwd": str(tmp_path),
    }

    line_events = _line_events(events)
    assert len(line_events) == 3
    first_line = next(
        event for event in line_events if event["payload"]["line"] == "first"
    )
    assert first_line["payload"] == {
        "stream": "stdout",
        "line": "first",
        "exit_code": None,
        "duration_ms": None,
        "stdout": "",
        "stderr": "",
        "truncated": False,
        "dropped_lines": 0,
    }
    stdout_lines = [
        event["payload"]["line"]
        for event in line_events
        if event["payload"]["stream"] == "stdout"
    ]
    stderr_lines = [
        event["payload"]["line"]
        for event in line_events
        if event["payload"]["stream"] == "stderr"
    ]
    assert stdout_lines == ["first", "second"]
    assert stderr_lines == ["warn one"]

    final = events[-1]
    assert final["kind"] == "tool_result"
    payload = final["payload"]
    assert payload["stream"] is None
    assert payload["exit_code"] == 0
    assert isinstance(payload["duration_ms"], int) and payload["duration_ms"] >= 0
    assert payload["stdout"] == "first\n\nsecond"
    assert payload["stderr"] == "warn one"
    assert payload["truncated"] is False
    assert payload["dropped_lines"] == 0


def test_interleaved_lines_keep_their_observed_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run_store: RunStore
) -> None:
    run_id = _activate_run(monkeypatch, run_store)
    command = _python(
        """
        import sys, time

        for tag, stream in (
            ("a", sys.stdout),
            ("b", sys.stderr),
            ("c", sys.stdout),
            ("d", sys.stderr),
        ):
            stream.write(tag + "\\n")
            stream.flush()
            time.sleep(0.15)
        """
    )

    cli_tools._run_command(command, "", tmp_path, 60.0)

    assert _stream_pairs(_events(run_store, run_id)) == [
        ("stdout", "a"),
        ("stderr", "b"),
        ("stdout", "c"),
        ("stderr", "d"),
    ]


def test_line_events_stop_at_the_cap_and_the_final_event_reports_the_drops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run_store: RunStore
) -> None:
    run_id = _activate_run(monkeypatch, run_store)
    command = _python(
        """
        for index in range(205):
            print(f"line-{index:03d}")
        """
    )

    cli_tools._run_command(command, "", tmp_path, 60.0)

    events = _events(run_store, run_id)
    assert events[0]["kind"] == "tool_call"
    assert len(events) == 1 + 200 + 1

    line_events = _line_events(events)
    assert len(line_events) == cli_tools.MAX_STREAM_EVENTS_PER_COMMAND == 200
    assert [event["payload"]["line"] for event in line_events] == [
        f"line-{index:03d}" for index in range(200)
    ]

    final = events[-1]
    assert final["kind"] == "tool_result"
    payload = final["payload"]
    assert payload["stream"] is None
    assert payload["exit_code"] == 0
    assert payload["truncated"] is True
    assert payload["dropped_lines"] == 5
    assert payload["stdout"].startswith("line-000")
    assert "line-204" in payload["stdout"]
    assert _live_helper_threads() == []


def test_run_store_applies_the_field_caps_to_streamed_payloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run_store: RunStore
) -> None:
    run_id = _activate_run(monkeypatch, run_store)
    command = _python("print('z' * 5000)")

    cli_tools._run_command(command, "", tmp_path, 60.0)

    events = _events(run_store, run_id)
    line_payload = _line_events(events)[0]["payload"]
    assert line_payload["line"] == "z" * 1000 + "\n... [truncated 4000 chars]"

    final_payload = events[-1]["payload"]
    assert final_payload["stdout"] == "z" * 4000 + "\n... [truncated 1000 chars]"


def test_missing_executable_with_a_run_context_records_the_call_and_the_final_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run_store: RunStore
) -> None:
    run_id = _activate_run(monkeypatch, run_store)
    command = [str(tmp_path / "no-such-binary")]

    result = cli_tools._run_command(command, "", tmp_path, 60.0)

    assert result.startswith(f"failed to run {' '.join(command)}: ")
    events = _events(run_store, run_id)
    assert [event["kind"] for event in events] == ["tool_call", "tool_result"]
    payload = events[-1]["payload"]
    assert payload["stream"] is None
    assert payload["exit_code"] is None
    assert payload["stdout"] == "" and payload["stderr"] == ""
    assert payload["truncated"] is False
    assert payload["dropped_lines"] == 0


# -- no run context ------------------------------------------------------


def test_without_a_run_context_the_registry_is_never_touched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _bomb(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("no registry work may happen without a run context")

    monkeypatch.setattr(cli_tools, "_resolve_run_store", _bomb)
    monkeypatch.setattr(cli_tools, "safe_append_event", _bomb)
    command = _python("import sys\nprint('hello')\nsys.stderr.write('warn\\n')")

    assert get_current_run_id() is None
    result = cli_tools._run_command(command, "", tmp_path, 60.0)

    assert result == _reference_run_command(command, "", tmp_path, 60.0)


def test_an_unavailable_run_store_degrades_to_no_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENV_RUN_ID, new_run_id())
    monkeypatch.setattr(cli_tools, "_resolve_run_store", lambda: None)
    command = _python("print('hi')")

    result = cli_tools._run_command(command, "", tmp_path, 60.0)

    assert result == _reference_run_command(command, "", tmp_path, 60.0)
    assert _live_helper_threads() == []
