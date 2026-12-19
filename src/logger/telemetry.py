"""Abstract telemetry facade and LLM request instrumentation.

:class:`TelemetryLogger` is an abstract, backend-agnostic facade. Concrete
implementations (for example :class:`logger.loki.LokiTelemetryLogger`) own
record delivery. The base class owns:

* record construction and identity enrichment (the OpenTelemetry ``trace_id``);
* OpenTelemetry span helpers;
* LLM request instrumentation (token usage, duration, model identity, and
  truncated prompt/response text).

Identity model:

* ``trace_id`` is the single identity attribute on every record. It comes from
  OpenTelemetry and is propagated across processes through the standard W3C
  ``TRACEPARENT`` header: the initial entrypoint starts a root span and exports
  the header, and child processes inherit it from the environment.

Every LLM request record includes the model name as the ``model`` attribute.
"""

from __future__ import annotations

import contextlib
import time
import uuid
from abc import ABC, abstractmethod
from typing import Any, Dict, Iterator, Optional

from logger.metrics import MetricsRecorder
from logger.tokens import TokenUsage, extract_token_usage
from logger.tracer import Tracer, otel_enabled, shutdown_tracing

DEFAULT_PROMPT_CHAR_LIMIT = 4_000
DEFAULT_RESPONSE_CHAR_LIMIT = 4_000

#: Logger event record type.
TelemetryRecord = Dict[str, Any]


def new_conversation_id(prefix: str = "conversation") -> str:
    """Generate a unique conversation_id for a human<->agent interaction."""
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def model_identity(model: Any) -> Optional[str]:
    """Return the model name for a chat model, if it exposes one."""
    if model is None:
        return None
    for attr in ("model_name", "model", "model_id"):
        value = getattr(model, attr, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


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


class TelemetryLogger(ABC):
    """Abstract structured telemetry facade with injectable tracing."""

    def __init__(
        self,
        *,
        tracer: Optional[Tracer] = None,
        metrics: Optional[MetricsRecorder] = None,
        service_name: str = "agentic-orchestrator",
        default_agent: str = "orchestrator",
        default_stream: str = "orchestrator",
        prompt_char_limit: int = DEFAULT_PROMPT_CHAR_LIMIT,
        response_char_limit: int = DEFAULT_RESPONSE_CHAR_LIMIT,
        enabled: bool = True,
    ) -> None:
        self._tracer = tracer or Tracer(service_name=service_name)
        self._metrics = metrics
        self._default_agent = default_agent
        self._default_stream = default_stream or "orchestrator"
        self._prompt_char_limit = prompt_char_limit
        self._response_char_limit = response_char_limit
        self._enabled = enabled
        self._tracer.ensure_trace_id()

    @abstractmethod
    def emit(self, record: TelemetryRecord) -> bool:
        """Deliver a fully enriched telemetry record to the backend."""

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def tracer(self) -> Tracer:
        return self._tracer

    @property
    def metrics(self) -> Optional[MetricsRecorder]:
        return self._metrics

    @property
    def trace_id(self) -> Optional[str]:
        return self._tracer.current_trace_id()

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)

    # -- record emission -------------------------------------------------

    def _publish(self, record: TelemetryRecord) -> None:
        if not self._enabled:
            return
        enriched = dict(record)
        enriched.setdefault("agent", self._default_agent)
        trace_id = self._tracer.current_trace_id()
        if trace_id:
            enriched["trace_id"] = trace_id
        span_id = self._tracer.current_span_id()
        if span_id:
            enriched["span_id"] = span_id
        try:
            self.emit(enriched)
        except Exception:  # noqa: BLE001 - telemetry must never break callers
            return

    def log(
        self,
        event: str,
        *,
        agent: Optional[str] = None,
        stream: Optional[str] = None,
        project: Optional[str] = None,
        level: str = "info",
        **fields: Any,
    ) -> None:
        """Emit an arbitrary structured record."""
        resolved_stream = stream or self._default_stream
        record: TelemetryRecord = {
            "event": event,
            "agent": agent or self._default_agent,
            "component": resolved_stream,
            "stream": resolved_stream,
            "level": level,
            "timestamp": _now_iso(),
        }
        if project:
            record["project"] = project
        record.update({key: value for key, value in fields.items() if value is not None})
        self._publish(record)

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
        stream: Optional[str] = None,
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
        stream: Optional[str] = None,
        project: Optional[str] = None,
        error: Optional[str] = None,
        **fields: Any,
    ) -> TokenUsage:
        """Record one LLM request including token usage for cost validation."""
        resolved_usage = usage or extract_token_usage(response)
        model_name = resolved_usage.model or model_identity(model)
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
            **{key: value for key, value in record_fields.items() if value is not None},
        )
        if self._metrics is not None:
            self._metrics.record_llm_request(
                agent=agent,
                model=model_name,
                provider=resolved_usage.provider,
                stream=stream or self._default_stream,
                project=project,
                input_tokens=resolved_usage.input_tokens,
                output_tokens=resolved_usage.output_tokens,
                cached_tokens=resolved_usage.cached_tokens,
                duration_ms=duration_ms,
                status="error" if error else "ok",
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
        stream: Optional[str] = None,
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
        stream: Optional[str] = None,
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
        stream: Optional[str] = None,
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
        span_attributes: Dict[str, Any] = {}
        model_name = model_identity(self._model)
        if model_name:
            span_attributes["llm.model"] = model_name
        try:
            with self._telemetry.span(
                "llm.request",
                agent=self._agent,
                kind="client",
                attributes=span_attributes,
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

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        """Bind tools while staying instrumented.

        ``__getattr__`` would forward to the wrapped model and return a plain
        ``RunnableBinding``, silently dropping LLM request records for every
        tool-bound agent.
        """
        bound = self._model.bind_tools(tools, **kwargs)
        if isinstance(bound, InstrumentedModel):
            return bound
        return InstrumentedModel(
            bound,
            telemetry=self._telemetry,
            agent=self._agent,
            stream=self._stream,
            project=self._project,
            record_fields=self._record_fields,
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self._model, name)


def _model_identity(model: Any) -> Optional[str]:
    """Backwards-compatible private alias for :func:`model_identity`."""
    return model_identity(model)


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


__all__ = [
    "DEFAULT_PROMPT_CHAR_LIMIT",
    "DEFAULT_RESPONSE_CHAR_LIMIT",
    "InstrumentedModel",
    "TelemetryLogger",
    "TelemetryRecord",
    "TokenUsage",
    "extract_token_usage",
    "model_identity",
    "new_conversation_id",
    "otel_enabled",
    "shutdown_tracing",
]
