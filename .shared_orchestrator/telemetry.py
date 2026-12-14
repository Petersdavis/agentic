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
from typing import Any, Dict, Optional

try:
    from observability import current_span_id, current_trace_id, set_span_attributes
except Exception:  # noqa: BLE001 - observability is optional
    def current_span_id() -> Optional[str]:  # type: ignore[misc]
        return None

    def current_trace_id() -> Optional[str]:  # type: ignore[misc]
        return None

    def set_span_attributes(span: Any, attributes: Dict[str, Any]) -> None:  # type: ignore[misc]
        return None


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

    def log_agent_event(
        self,
        *,
        agent: str,
        stream: str = "orchestrator",
        thread_id: Optional[str] = None,
        span_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
        model: Optional[str] = None,
        input_tokens: Optional[int] = None,
        output_tokens: Optional[int] = None,
        total_tokens: Optional[int] = None,
        command_count: Optional[int] = None,
        diff_lines: Optional[int] = None,
        duration_ms: Optional[float] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Log a structured agent execution event with observability fields.

        Emits a single-line key=value record to the appropriate stream log and
        mirrors the same fields onto the currently active OTel span (if any).
        """
        resolved_span = span_id or current_span_id()
        resolved_trace = current_trace_id()
        fields: Dict[str, Any] = {
            "agent": agent,
            "thread_id": thread_id,
            "span_id": resolved_span,
            "trace_id": resolved_trace,
            "conversation_id": conversation_id,
            "model": model,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": total_tokens,
            "command_count": command_count,
            "diff_lines": diff_lines,
            "duration_ms": round(duration_ms, 2) if duration_ms is not None else None,
        }
        if extra:
            fields.update(extra)
        rendered = " ".join(
            f"{key}={value}" for key, value in fields.items() if value is not None
        )
        tag = f"AGENT:{agent.upper()}"
        target = {
            "worker": self.worker_log,
            "memory": self.memory_log,
            "container": self.container_log,
        }.get(stream, self.orchestrator_log)
        self._append(target, tag, rendered)

        # Mirror onto the active OTel span for Tempo/Grafana correlation.
        try:
            from opentelemetry import trace as _otel_trace

            span = _otel_trace.get_current_span()
            if span is not None and getattr(span, "is_recording", lambda: False)():
                attrs: Dict[str, Any] = {}
                if thread_id:
                    attrs["agent.thread_id"] = thread_id
                if conversation_id:
                    attrs["agent.conversation_id"] = conversation_id
                if model:
                    attrs["llm.model"] = model
                if input_tokens is not None:
                    attrs["llm.usage.input_tokens"] = input_tokens
                if output_tokens is not None:
                    attrs["llm.usage.output_tokens"] = output_tokens
                if total_tokens is not None:
                    attrs["llm.usage.total_tokens"] = total_tokens
                if command_count is not None:
                    attrs["agent.command_count"] = command_count
                if diff_lines is not None:
                    attrs["agent.diff_lines"] = diff_lines
                if duration_ms is not None:
                    attrs["agent.duration_ms"] = round(duration_ms, 2)
                set_span_attributes(span, attrs)
        except Exception:  # noqa: BLE001
            pass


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
