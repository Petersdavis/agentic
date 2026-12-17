"""Telemetry facade and LLM request instrumentation.

:class:`TelemetryLogger` is a thin facade composing injectable components:

* :class:`~logger.tracer.Tracer` — OpenTelemetry spans and trace correlation
* :class:`~logger.sinks.LokiSink` / :class:`~logger.sinks.FileSink` — output
* :class:`~logger.tokens.TokenUsage` — token accounting for cost validation

Each record is a structured JSON-serializable dict carrying a unique ``event``
name, an ``agent`` label, optional ``project``/``stream`` labels, and whatever
fields the call site provides. Every LLM request is captured through
:meth:`TelemetryLogger.record_llm_request` (via :meth:`TelemetryLogger.wrap_model`
or :meth:`TelemetryLogger.invoke_model`), including token usage, duration,
model identity, and truncated prompt/response text.
"""

from __future__ import annotations

import contextlib
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, Optional, Sequence

from logger.sinks import (
    FallbackSink,
    FileSink,
    LokiSink,
    TelemetrySink,
)
from logger.tokens import TokenUsage, extract_token_usage
from logger.tracer import Tracer, otel_enabled, shutdown_tracing

DEFAULT_PROMPT_CHAR_LIMIT = 4_000
DEFAULT_RESPONSE_CHAR_LIMIT = 4_000

#: Logger event record type.
TelemetryRecord = Dict[str, Any]


def new_thread_id(project_id: Optional[str] = None) -> str:
    """Generate a unique thread_id for a single execution."""
    suffix = uuid.uuid4().hex[:12]
    prefix = f"orchestrator-{project_id}" if project_id else "orchestrator"
    return f"{prefix}-{suffix}"


def new_conversation_id(prefix: str = "conversation") -> str:
    """Generate a unique conversation_id for a human<->agent interaction."""
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _truncate_text(value: Any, limit: int) -> Optional[str]:
    if value is None:
        return None
    text = str(value)
    if limit and len(text) > limit:
        return text[:limit].rstrip() + f"...<truncated {len(text) - limit} chars>"
    return text


def _messages_summary(messages: Any, limit: int) -> Optional[str]:
    """Render LangChain-style messages into a single truncated text blob."""
    if messages is None:
        return None
    if isinstance(messages, str):
        return _truncate_text(messages, limit)
    parts: list[str] = []
    try:
        for message in messages:
            role = type(message).__name__.replace("Message", "").lower() or "msg"
            content = getattr(message, "content", message)
            if isinstance(content, list):
                content = "".join(
                    str(block.get("text", block)) if isinstance(block, dict) else str(block)
                    for block in content
                )
            parts.append(f"[{role}] {content}")
    except TypeError:
        return _truncate_text(messages, limit)
    return _truncate_text("\n".join(parts), limit)


class TelemetryLogger:
    """Structured telemetry facade with injectable sinks and tracing."""

    def __init__(
        self,
        *,
        sinks: Optional[Sequence[TelemetrySink]] = None,
        tracer: Optional[Tracer] = None,
        logs_dir: Optional[Path | str] = None,
        loki_url: Optional[str] = None,
        service_name: str = "agentic-orchestrator",
        default_agent: str = "orchestrator",
        prompt_char_limit: int = DEFAULT_PROMPT_CHAR_LIMIT,
        response_char_limit: int = DEFAULT_RESPONSE_CHAR_LIMIT,
        enabled: bool = True,
    ) -> None:
        self._sinks: list[TelemetrySink] = list(sinks) if sinks else self._default_sinks(logs_dir, loki_url)
        self._tracer = tracer or Tracer(service_name=service_name)
        self._default_agent = default_agent
        self._prompt_char_limit = prompt_char_limit
        self._response_char_limit = response_char_limit
        self._enabled = enabled

    @staticmethod
    def _default_sinks(
        logs_dir: Optional[Path | str], loki_url: Optional[str]
    ) -> list[TelemetrySink]:
        """Loki first, falling back to a JSONL file when Loki is unreachable."""
        loki = LokiSink(loki_url)
        if logs_dir is None:
            return [loki]
        return [FallbackSink(loki, FileSink(Path(logs_dir) / "telemetry.jsonl"))]

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def tracer(self) -> Tracer:
        return self._tracer

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)

    # -- record emission -------------------------------------------------

    def _emit(self, record: TelemetryRecord) -> None:
        if not self._enabled:
            return
        enriched = dict(record)
        enriched.setdefault("agent", self._default_agent)
        trace_id = self._tracer.current_trace_id()
        span_id = self._tracer.current_span_id()
        if trace_id and "trace_id" not in enriched:
            enriched["trace_id"] = trace_id
        if span_id and "span_id" not in enriched:
            enriched["span_id"] = span_id
        for sink in self._sinks:
            try:
                sink.emit(enriched)
            except Exception:  # noqa: BLE001 - telemetry must never break callers
                continue

    def log(
        self,
        event: str,
        *,
        agent: Optional[str] = None,
        stream: str = "orchestrator",
        project: Optional[str] = None,
        level: str = "info",
        **fields: Any,
    ) -> None:
        """Emit an arbitrary structured record."""
        record: TelemetryRecord = {
            "event": event,
            "agent": agent or self._default_agent,
            "component": stream,
            "stream": stream,
            "level": level,
            "timestamp": _now_iso(),
        }
        if project:
            record["project"] = project
        record.update({key: value for key, value in fields.items() if value is not None})
        self._emit(record)

    def log_orchestrator(self, message: str, **fields: Any) -> None:
        self.log("message", stream="orchestrator", level="info", message=message, **fields)

    def log_worker(self, message: str, **fields: Any) -> None:
        self.log("message", stream="worker", level="info", message=message, **fields)

    def log_memory(self, message: str, **fields: Any) -> None:
        self.log("message", stream="memory", level="info", message=message, **fields)

    def log_container(
        self,
        cmd: str,
        exit_code: int,
        stdout: str = "",
        stderr: str = "",
        image: str = "",
    ) -> None:
        self.log(
            "container_exec",
            stream="container",
            level="info" if exit_code == 0 else "error",
            command=cmd,
            exit_code=exit_code,
            image=image,
            stdout=stdout or None,
            stderr=stderr or None,
        )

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
        cached_tokens: Optional[int] = None,
        command_count: Optional[int] = None,
        diff_lines: Optional[int] = None,
        duration_ms: Optional[float] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Log a structured agent execution event with token/observability fields."""
        fields: Dict[str, Any] = {
            "thread_id": thread_id,
            "span_id": span_id,
            "conversation_id": conversation_id,
            "model": model,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": total_tokens,
            "cached_tokens": cached_tokens,
            "command_count": command_count,
            "diff_lines": diff_lines,
            "duration_ms": round(duration_ms, 2) if duration_ms is not None else None,
        }
        if extra:
            fields.update(extra)
        self.log(
            "agent_event",
            agent=agent,
            stream=stream,
            command_count=command_count,
            **{key: value for key, value in fields.items() if value is not None},
        )
        # Mirror token/agent attributes onto the active span for Tempo correlation.
        span = self._active_span()
        if span is not None:
            attrs: Dict[str, Any] = {"agent.name": agent}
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
            if cached_tokens is not None:
                attrs["llm.usage.cached_tokens"] = cached_tokens
            if duration_ms is not None:
                attrs["agent.duration_ms"] = round(duration_ms, 2)
            self._tracer.set_attributes(span, attrs)

    @staticmethod
    def _active_span() -> Any:
        try:
            from opentelemetry import trace as _otel_trace

            span = _otel_trace.get_current_span()
            if span is not None and getattr(span, "is_recording", lambda: False)():
                return span
        except Exception:  # noqa: BLE001
            pass
        return None

    # -- spans -----------------------------------------------------------

    @contextlib.contextmanager
    def span(
        self,
        name: str,
        *,
        agent: Optional[str] = None,
        kind: str = "internal",
        attributes: Optional[Dict[str, Any]] = None,
        **fields: Any,
    ) -> Iterator[Any]:
        """Open a tracing span bound to an agent label."""
        attrs = dict(attributes or {})
        attrs.setdefault("agent.name", agent or self._default_agent)
        with self._tracer.span(name, kind=kind, attributes=attrs) as active:
            yield active

    # -- LLM request capture ---------------------------------------------

    def record_llm_request(
        self,
        *,
        agent: str,
        model: Any = None,
        prompt: Any = None,
        response: Any = None,
        usage: Optional[TokenUsage] = None,
        duration_ms: Optional[float] = None,
        stream: str = "orchestrator",
        project: Optional[str] = None,
        error: Optional[str] = None,
        **fields: Any,
    ) -> TokenUsage:
        """Record one LLM request including token usage for cost validation."""
        resolved_usage = usage or extract_token_usage(response)
        model_name = resolved_usage.model or _model_identity(model)
        text = _response_text(response)
        record_fields: Dict[str, Any] = {
            "model": model_name,
            "provider": resolved_usage.provider,
            "input_tokens": resolved_usage.input_tokens,
            "output_tokens": resolved_usage.output_tokens,
            "total_tokens": resolved_usage.total_tokens,
            "cached_tokens": resolved_usage.cached_tokens,
            "duration_ms": round(duration_ms, 2) if duration_ms is not None else None,
            "prompt": _messages_summary(prompt, self._prompt_char_limit),
            "response": _truncate_text(text, self._response_char_limit),
            "error": error,
        }
        record_fields.update(fields)
        self.log(
            "llm_request",
            agent=agent,
            stream=stream,
            project=project,
            level="error" if error else "info",
            **{k: v for k, v in record_fields.items() if v is not None},
        )
        span = self._active_span()
        if span is not None:
            attrs: Dict[str, Any] = {"llm.model": model_name}
            if resolved_usage.input_tokens:
                attrs["llm.usage.input_tokens"] = resolved_usage.input_tokens
            if resolved_usage.output_tokens:
                attrs["llm.usage.output_tokens"] = resolved_usage.output_tokens
            if resolved_usage.total_tokens:
                attrs["llm.usage.total_tokens"] = resolved_usage.total_tokens
            if resolved_usage.cached_tokens:
                attrs["llm.usage.cached_tokens"] = resolved_usage.cached_tokens
            if duration_ms is not None:
                attrs["llm.duration_ms"] = round(duration_ms, 2)
            self._tracer.set_attributes(span, attrs)
        return resolved_usage

    def wrap_model(
        self,
        model: Any,
        *,
        agent: str,
        stream: str = "orchestrator",
        project: Optional[str] = None,
        record_fields: Optional[Dict[str, Any]] = None,
    ) -> Any:
        """Wrap a model so every ``invoke`` records an LLM request event.

        Wrapping is idempotent: an already-instrumented model is returned
        unchanged so a model shared across layers (for example a
        ``ModelBacked`` pipeline handing its wrapped model to an agent) is not
        instrumented twice and does not double-log requests.
        """
        if model is None or not self._enabled:
            return model
        if isinstance(model, InstrumentedModel):
            return model
        return InstrumentedModel(
            model,
            telemetry=self,
            agent=agent,
            stream=stream,
            project=project,
            record_fields=record_fields,
        )

    def invoke_model(
        self,
        model: Any,
        messages: Any,
        *,
        agent: str,
        stream: str = "orchestrator",
        project: Optional[str] = None,
        record_fields: Optional[Dict[str, Any]] = None,
        **invoke_kwargs: Any,
    ) -> Any:
        """Invoke ``model`` while recording the request and token usage.

        ``record_fields`` are attached to the telemetry record only and are
        never forwarded to the underlying model's ``invoke`` method.
        """
        wrapped = self.wrap_model(
            model,
            agent=agent,
            stream=stream,
            project=project,
            record_fields=record_fields,
        )
        if wrapped is model:
            return model.invoke(messages, **invoke_kwargs)
        return wrapped.invoke(messages, **invoke_kwargs)


class InstrumentedModel:
    """Transparent model wrapper that records LLM request metrics per call."""

    def __init__(
        self,
        model: Any,
        *,
        telemetry: TelemetryLogger,
        agent: str,
        stream: str = "orchestrator",
        project: Optional[str] = None,
        record_fields: Optional[Dict[str, Any]] = None,
    ) -> None:
        self._model = model
        self._telemetry = telemetry
        self._agent = agent
        self._stream = stream
        self._project = project
        self._record_fields = dict(record_fields or {})

    def invoke(self, messages: Any, **kwargs: Any) -> Any:
        started = time.perf_counter()
        try:
            with self._telemetry.span(
                "llm.request", agent=self._agent, kind="client"
            ):
                response = self._model.invoke(messages, **kwargs)
        except Exception as exc:  # noqa: BLE001 - record failure then re-raise
            self._telemetry.record_llm_request(
                agent=self._agent,
                model=self._model,
                prompt=messages,
                duration_ms=(time.perf_counter() - started) * 1000,
                stream=self._stream,
                project=self._project,
                error=str(exc),
                **self._record_fields,
            )
            raise
        self._telemetry.record_llm_request(
            agent=self._agent,
            model=self._model,
            prompt=messages,
            response=response,
            duration_ms=(time.perf_counter() - started) * 1000,
            stream=self._stream,
            project=self._project,
            **self._record_fields,
        )
        return response

    def __getattr__(self, name: str) -> Any:
        return getattr(self._model, name)


def _model_identity(model: Any) -> Optional[str]:
    if model is None:
        return None
    for attr in ("model_name", "model", "model_id"):
        value = getattr(model, attr, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _response_text(response: Any) -> Optional[str]:
    if response is None:
        return None
    if isinstance(response, str):
        return response
    content = getattr(response, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text", "")))
        return "".join(parts) or None
    return str(response) if content is None else None


def _now_iso() -> str:
    import datetime

    return datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"
    )


def build_telemetry(
    *,
    logs_dir: Optional[Path | str] = None,
    loki_url: Optional[str] = None,
    default_agent: str = "orchestrator",
    enabled: bool = True,
) -> TelemetryLogger:
    """Factory for a default-configured :class:`TelemetryLogger`.

    Callers inject the returned instance into pipelines and agents; there is no
    hidden global singleton.
    """
    return TelemetryLogger(
        logs_dir=logs_dir,
        loki_url=loki_url,
        default_agent=default_agent,
        enabled=enabled,
    )


__all__ = [
    "DEFAULT_RESPONSE_CHAR_LIMIT",
    "DEFAULT_PROMPT_CHAR_LIMIT",
    "InstrumentedModel",
    "TelemetryLogger",
    "TelemetryRecord",
    "TokenUsage",
    "build_telemetry",
    "extract_token_usage",
    "new_conversation_id",
    "new_thread_id",
    "otel_enabled",
    "shutdown_tracing",
]
