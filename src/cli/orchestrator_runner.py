"""Stream the orchestrator agent as a subprocess for the interactive CLI.

The CLI launches the orchestrator in a child process so its stdout can be
streamed live while the master agent conversation is paused. When the child
exits, or when the user presses ``Esc`` or ``Ctrl-C``, the CLI returns to the
interactive prompt.
"""

from __future__ import annotations

import os
import select
import signal
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Sequence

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


@dataclass
class OrchestratorRunResult:
    """Outcome of a streamed orchestrator subprocess."""

    output: str = ""
    returncode: Optional[int] = None
    interrupted: bool = False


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

    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd or REPO_ROOT),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        env=resolved_env,
    )
    assert proc.stdin is not None and proc.stdout is not None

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
    return OrchestratorRunResult(
        output="\n".join(output_lines),
        returncode=returncode,
        interrupted=interrupted,
    )
