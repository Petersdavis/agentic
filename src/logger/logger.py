"""Multi-stream logging and telemetry for agentic orchestrator.

Manages dedicated log files under plan/logs/:
- orchestrator.log: High-level graph transitions, planner decisions, reviewer evaluations.
- worker.log: Task prompts, tool invocations, code writing attempts, diff notes.
- container.log: Isolated Docker executions, commands, exit codes, stdout/stderr.
"""

from __future__ import annotations

import contextlib
import datetime
import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Iterator, Optional
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

try:  # pragma: no cover - import guard exercised indirectly
    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    _OTEL_AVAILABLE = True
except Exception:  # noqa: BLE001 - any import failure => no-op mode
    trace = None  # type: ignore[assignment]
    Resource = None  # type: ignore[assignment]
    TracerProvider = None  # type: ignore[assignment]
    BatchSpanProcessor = None  # type: ignore[assignment]
    OTLPSpanExporter = None  # type: ignore[assignment]
    _OTEL_AVAILABLE = False


DEFAULT_OTLP_ENDPOINT = "http://127.0.0.1:4317"
DEFAULT_SERVICE_NAME = "agentic-orchestrator"

_TRACER_PROVIDER: Any = None
_INITIALIZED = False


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off", ""}


def otel_enabled() -> bool:
    """Return True when tracing is available and not explicitly disabled."""
    return _OTEL_AVAILABLE and _env_flag("AGENTIC_OTEL_ENABLED", True)


def new_thread_id(project_id: Optional[str] = None) -> str:
    """Generate a unique thread_id for a single CLI execution."""
    suffix = uuid.uuid4().hex[:12]
    prefix = f"orchestrator-{project_id}" if project_id else "orchestrator"
    return f"{prefix}-{suffix}"


def new_conversation_id(prefix: str = "conversation") -> str:
    """Generate a unique conversation_id for a human<->agent interaction."""
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def init_tracing(
    *,
    endpoint: Optional[str] = None,
    service_name: Optional[str] = None,
    force: bool = False,
) -> bool:
    """Configure the global tracer provider to export OTLP to Alloy."""
    global _TRACER_PROVIDER, _INITIALIZED
    if not otel_enabled():
        return False
    if _INITIALIZED and not force:
        return True

    resolved_endpoint = endpoint or os.environ.get("AGENTIC_OTEL_ENDPOINT", DEFAULT_OTLP_ENDPOINT)
    resolved_service = service_name or os.environ.get("AGENTIC_OTEL_SERVICE_NAME", DEFAULT_SERVICE_NAME)

    try:
        resource = Resource.create({"service.name": resolved_service})
        provider = TracerProvider(resource=resource)
        exporter = OTLPSpanExporter(endpoint=resolved_endpoint, insecure=True)
        provider.add_span_processor(BatchSpanProcessor(exporter))
        trace.set_tracer_provider(provider)
        _TRACER_PROVIDER = provider
        _INITIALIZED = True
        return True
    except Exception:  # noqa: BLE001 - never break the orchestrator on tracing setup
        _INITIALIZED = False
        return False


def shutdown_tracing() -> None:
    """Flush and shut down the tracer provider (best-effort)."""
    global _TRACER_PROVIDER, _INITIALIZED
    if _TRACER_PROVIDER is not None:
        try:
            _TRACER_PROVIDER.shutdown()
        except Exception:  # noqa: BLE001
            pass
    _TRACER_PROVIDER = None
    _INITIALIZED = False


def get_tracer(name: str = "agentic.orchestrator") -> Any:
    """Return an OTel tracer, or None when tracing is unavailable."""
    if not otel_enabled():
        return None
    if not _INITIALIZED:
        init_tracing()
    try:
        return trace.get_tracer(name)
    except Exception:  # noqa: BLE001
        return None


def current_span_id() -> Optional[str]:
    """Return the hex span_id of the currently active span, if any."""
    if not otel_enabled():
        return None
    try:
        span = trace.get_current_span()
        ctx = span.get_span_context() if span is not None else None
        if ctx is not None and getattr(ctx, "is_valid", False):
            return format(ctx.span_id, "016x")
    except Exception:  # noqa: BLE001
        pass
    return None


def current_trace_id() -> Optional[str]:
    """Return the hex trace_id of the currently active span, if any."""
    if not otel_enabled():
        return None
    try:
        span = trace.get_current_span()
        ctx = span.get_span_context() if span is not None else None
        if ctx is not None and getattr(ctx, "is_valid", False):
            return format(ctx.trace_id, "032x")
    except Exception:  # noqa: BLE001
        pass
    return None


@contextlib.contextmanager
def start_span(
    name: str,
    *,
    kind: str = "internal",
    attributes: Optional[Dict[str, Any]] = None,
    tracer_name: str = "agentic.orchestrator",
) -> Iterator[Any]:
    """Context manager yielding an active span (or None when disabled)."""
    tracer = get_tracer(tracer_name)
    if tracer is None:
        yield None
        return

    span_kind = trace.SpanKind.INTERNAL
    if kind == "server":
        span_kind = trace.SpanKind.SERVER
    elif kind == "client":
        span_kind = trace.SpanKind.CLIENT
    elif kind == "producer":
        span_kind = trace.SpanKind.PRODUCER
    elif kind == "consumer":
        span_kind = trace.SpanKind.CONSUMER

    with tracer.start_as_current_span(name, kind=span_kind) as span:
        if attributes:
            for key, value in attributes.items():
                if value is not None:
                    try:
                        span.set_attribute(key, value)
                    except Exception:  # noqa: BLE001
                        pass
        try:
            yield span
        except Exception as exc:  # noqa: BLE001
            try:
                span.record_exception(exc)
                span.set_status(trace.Status(trace.StatusCode.ERROR, str(exc)))
            except Exception:  # noqa: BLE001
                pass
            raise


def set_span_attributes(span: Any, attributes: Dict[str, Any]) -> None:
    """Best-effort attribute setter that tolerates a None/disabled span."""
    if span is None:
        return
    for key, value in attributes.items():
        if value is None:
            continue
        try:
            span.set_attribute(key, value)
        except Exception:  # noqa: BLE001
            pass


def extract_token_usage(response: Any) -> Dict[str, int]:
    """Extract token usage from a LangChain AIMessage-like response."""
    usage: Dict[str, int] = {}
    if response is None:
        return usage

    meta = getattr(response, "usage_metadata", None)
    if isinstance(meta, dict):
        input_tokens = meta.get("input_tokens")
        output_tokens = meta.get("output_tokens")
        total_tokens = meta.get("total_tokens")
        if input_tokens is not None:
            usage["input_tokens"] = int(input_tokens)
        if output_tokens is not None:
            usage["output_tokens"] = int(output_tokens)
        if total_tokens is not None:
            usage["total_tokens"] = int(total_tokens)
        if usage:
            if "total_tokens" not in usage and "input_tokens" in usage and "output_tokens" in usage:
                usage["total_tokens"] = usage["input_tokens"] + usage["output_tokens"]
            return usage

    resp_meta = getattr(response, "response_metadata", None)
    if isinstance(resp_meta, dict):
        token_usage = resp_meta.get("token_usage") or resp_meta.get("usage") or {}
        if isinstance(token_usage, dict):
            mapping = {
                "prompt_tokens": "input_tokens",
                "completion_tokens": "output_tokens",
                "input_tokens": "input_tokens",
                "output_tokens": "output_tokens",
                "total_tokens": "total_tokens",
            }
            for source, target in mapping.items():
                value = token_usage.get(source)
                if value is not None:
                    usage[target] = int(value)
            if usage:
                if "total_tokens" not in usage and "input_tokens" in usage and "output_tokens" in usage:
                    usage["total_tokens"] = usage["input_tokens"] + usage["output_tokens"]
                return usage

    return usage


class TelemetryLogger:
    """Manages thread-safe multi-stream file logging under plan/logs/."""

    def __init__(self, logs_dir: Path | str, loki_url: Optional[str] = None, loki_timeout: float = 1.5) -> None:
        self.logs_dir = Path(logs_dir).resolve()
        self.logs_dir.mkdir(parents=True, exist_ok=True)

        self.orchestrator_log = self.logs_dir / "orchestrator.log"
        self.worker_log = self.logs_dir / "worker.log"
        self.container_log = self.logs_dir / "container.log"
        self.memory_log = self.logs_dir / "memory.log"

        self._lock = threading.Lock()
        self._loki_url = (loki_url or os.getenv("LOKI_URL", "http://127.0.0.1:3100")).rstrip("/")
        self._loki_timeout = loki_timeout
        self._loki_available: Optional[bool] = None

    def _render_entry(self, tag: str, message: str) -> str:
        timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        return f"[{timestamp}] [{tag}] {message.strip()}"

    def _append(self, file_path: Path, tag: str, message: str) -> None:
        entry = self._render_entry(tag, message) + "\n"
        with self._lock:
            file_path.parent.mkdir(parents=True, exist_ok=True)
            with open(file_path, "a", encoding="utf-8") as f:
                f.write(entry)
                f.flush()

    def _loki_ready_url(self) -> str:
        return f"{self._loki_url}/ready"

    def _loki_push_url(self) -> str:
        return f"{self._loki_url}/loki/api/v1/push"

    def _check_loki_available(self) -> bool:
        if self._loki_available is not None:
            return self._loki_available

        try:
            with urlopen(Request(self._loki_ready_url(), method="GET"), timeout=self._loki_timeout) as response:
                self._loki_available = 200 <= getattr(response, "status", 200) < 300
        except (HTTPError, URLError, TimeoutError, OSError):
            self._loki_available = False
        return self._loki_available

    def _push_to_loki(self, stream: str, tag: str, message: str) -> bool:
        if not self._check_loki_available():
            return False

        entry = self._render_entry(tag, message)
        payload = {
            "streams": [
                {
                    "stream": {
                        "app": "agentic",
                        "component": stream,
                    },
                    "values": [[str(time.time_ns()), entry]],
                }
            ]
        }
        data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        request = Request(
            self._loki_push_url(),
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=self._loki_timeout):
                self._loki_available = True
                return True
        except (HTTPError, URLError, TimeoutError, OSError):
            self._loki_available = False
            return False

    def _emit(self, file_path: Path, stream: str, tag: str, message: str) -> None:
        # Prefer Loki; fall back to the local file only when Loki is unavailable.
        if self._push_to_loki(stream, tag, message):
            return
        self._append(file_path, tag, message)

    def log_orchestrator(self, message: str) -> None:
        """Log an orchestrator / planner / reviewer event."""
        self._emit(self.orchestrator_log, "orchestrator", "ORCHESTRATOR", message)

    def log_worker(self, message: str) -> None:
        """Log a code writer / worker agent event."""
        self._emit(self.worker_log, "worker", "WORKER", message)

    def log_memory(self, message: str) -> None:
        """Log a memory store or memory agent event."""
        self._emit(self.memory_log, "memory", "MEMORY", message)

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
        self._emit(self.container_log, "container", "CONTAINER", "\n".join(details))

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
        self._emit(target, stream, tag, rendered)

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


def init_telemetry(logs_dir: Path | str, loki_url: Optional[str] = None) -> TelemetryLogger:
    """Initialize and set global telemetry logger."""
    logger = TelemetryLogger(logs_dir, loki_url=loki_url)
    set_telemetry(logger)
    return logger

