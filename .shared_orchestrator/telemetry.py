"""Multi-stream logging and telemetry for agentic orchestrator.

Manages dedicated log files under plan/logs/:
- orchestrator.log: High-level graph transitions, planner decisions, reviewer evaluations.
- worker.log: Task prompts, tool invocations, code writing attempts, diff notes.
- container.log: Isolated Docker executions, commands, exit codes, stdout/stderr.
"""

from __future__ import annotations

import datetime
import threading
from pathlib import Path
from typing import Optional


class TelemetryLogger:
    """Manages thread-safe multi-stream file logging under plan/logs/."""

    def __init__(self, logs_dir: Path | str) -> None:
        self.logs_dir = Path(logs_dir).resolve()
        self.logs_dir.mkdir(parents=True, exist_ok=True)

        self.orchestrator_log = self.logs_dir / "orchestrator.log"
        self.worker_log = self.logs_dir / "worker.log"
        self.container_log = self.logs_dir / "container.log"
        self.memory_log = self.logs_dir / "memory.log"

        self._lock = threading.Lock()

    def _append(self, file_path: Path, tag: str, message: str) -> None:
        timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        entry = f"[{timestamp}] [{tag}] {message.strip()}\n"
        with self._lock:
            file_path.parent.mkdir(parents=True, exist_ok=True)
            with open(file_path, "a", encoding="utf-8") as f:
                f.write(entry)
                f.flush()

    def log_orchestrator(self, message: str) -> None:
        """Log an orchestrator / planner / reviewer event."""
        self._append(self.orchestrator_log, "ORCHESTRATOR", message)

    def log_worker(self, message: str) -> None:
        """Log a code writer / worker agent event."""
        self._append(self.worker_log, "WORKER", message)

    def log_memory(self, message: str) -> None:
        """Log a memory store or memory agent event."""
        self._append(self.memory_log, "MEMORY", message)

    def log_container(
        self,
        cmd: str,
        exit_code: int,
        stdout: str = "",
        stderr: str = "",
        image: str = "",
    ) -> None:
        """Log a Docker container execution event."""
        details = [
            f"Image: {image or 'unknown'}",
            f"Command: {cmd}",
            f"Exit Code: {exit_code}",
        ]
        if stdout:
            details.append(f"STDOUT:\n{stdout.strip()}")
        if stderr:
            details.append(f"STDERR:\n{stderr.strip()}")
        self._append(self.container_log, "CONTAINER", "\n".join(details))


_GLOBAL_TELEMETRY: Optional[TelemetryLogger] = None


def get_telemetry() -> Optional[TelemetryLogger]:
    """Retrieve global telemetry logger singleton."""
    return _GLOBAL_TELEMETRY


def set_telemetry(logger: Optional[TelemetryLogger]) -> None:
    """Set global telemetry logger singleton."""
    global _GLOBAL_TELEMETRY
    _GLOBAL_TELEMETRY = logger


def init_telemetry(logs_dir: Path | str) -> TelemetryLogger:
    """Initialize and set global telemetry logger."""
    logger = TelemetryLogger(logs_dir)
    set_telemetry(logger)
    return logger
