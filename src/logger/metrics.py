"""OpenTelemetry metrics for LLM, invocation, tool, and pipeline telemetry.

Metrics are emitted over OTLP and routed by Alloy into Mimir, so cost, latency,
and reliability questions can be answered with PromQL instead of log scans.
Attributes stay low-cardinality (role, agent, model, provider, stream, project,
entrypoint, pipeline, stage, status, error type) so series counts remain
bounded. See ``docs/decisions/0009-telemetry-invocation-contract.md``.

Metric names are OTel names; Mimir stores dots as underscores and counters
without a ``_total`` suffix (for example ``agent.invocation.count`` is queried
as ``agent_invocation_count``).
"""

from __future__ import annotations

import os
import threading
from typing import Any, Dict, Optional

from logger.invocation import classify_error, normalize_role
from logger.tracer import DEFAULT_OTLP_ENDPOINT, DEFAULT_SERVICE_NAME, otel_enabled

try:  # pragma: no cover - import guard exercised indirectly
    from opentelemetry import metrics as otel_metrics
    from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import (
        OTLPMetricExporter,
    )
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
    from opentelemetry.sdk.resources import Resource

    _METRICS_AVAILABLE = True
except Exception:  # noqa: BLE001 - any import failure => no-op mode
    otel_metrics = None  # type: ignore[assignment]
    OTLPMetricExporter = None  # type: ignore[assignment]
    MeterProvider = None  # type: ignore[assignment]
    PeriodicExportingMetricReader = None  # type: ignore[assignment]
    Resource = None  # type: ignore[assignment]
    _METRICS_AVAILABLE = False

DEFAULT_METRICS_EXPORT_INTERVAL_MS = 15_000
SERVICE_NAMESPACE = "agentic"
EXPORT_INTERVAL_ENV = "AGENTIC_METRICS_EXPORT_INTERVAL_MS"

_METER_PROVIDER_LOCK = threading.Lock()
_METER_PROVIDER_INITIALIZED = False
_METER_PROVIDER: Any = None


def _export_interval_ms() -> int:
    raw = os.environ.get(EXPORT_INTERVAL_ENV)
    if not raw:
        return DEFAULT_METRICS_EXPORT_INTERVAL_MS
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_METRICS_EXPORT_INTERVAL_MS
    return value if value > 0 else DEFAULT_METRICS_EXPORT_INTERVAL_MS


def _configure_global_meter_provider(endpoint: str, service_name: str) -> Any:
    """Configure the process-wide OTel meter provider exactly once."""
    global _METER_PROVIDER, _METER_PROVIDER_INITIALIZED
    with _METER_PROVIDER_LOCK:
        if _METER_PROVIDER_INITIALIZED:
            return _METER_PROVIDER
        try:
            exporter = OTLPMetricExporter(endpoint=endpoint, insecure=True)
            reader = PeriodicExportingMetricReader(
                exporter,
                export_interval_millis=_export_interval_ms(),
            )
            resource = Resource.create(
                {
                    "service.name": service_name,
                    "service.namespace": SERVICE_NAMESPACE,
                }
            )
            provider = MeterProvider(resource=resource, metric_readers=[reader])
            provider._agentic_service_name = service_name
            otel_metrics.set_meter_provider(provider)
            _METER_PROVIDER = provider
            _METER_PROVIDER_INITIALIZED = True
        except Exception:  # noqa: BLE001 - never break the app on metrics setup
            _METER_PROVIDER = None
            _METER_PROVIDER_INITIALIZED = False
        return _METER_PROVIDER


def _shutdown_provider(provider: Any) -> None:
    if provider is None:
        return
    try:
        provider.shutdown()
    except Exception:  # noqa: BLE001
        pass


def flush_metrics(timeout_millis: int = 2_000) -> None:
    """Force-flush the global meter provider (best-effort)."""
    provider = _METER_PROVIDER
    if provider is None:
        return
    try:
        provider.force_flush(timeout_millis)
    except Exception:  # noqa: BLE001
        pass


def shutdown_metrics() -> None:
    """Flush and shut down the global meter provider (best-effort)."""
    global _METER_PROVIDER, _METER_PROVIDER_INITIALIZED
    with _METER_PROVIDER_LOCK:
        provider = _METER_PROVIDER
        _METER_PROVIDER = None
        _METER_PROVIDER_INITIALIZED = False
    _shutdown_provider(provider)


def _base_attributes(
    *,
    agent: Optional[str],
    role: Optional[str] = None,
    model: Optional[str] = None,
    provider: Optional[str] = None,
    stream: Optional[str] = None,
    project: Optional[str] = None,
    entrypoint: Optional[str] = None,
    pipeline: Optional[str] = None,
    stage: Optional[str] = None,
) -> Dict[str, Any]:
    """Build the low-cardinality attribute bag shared by every instrument."""
    resolved_agent = str(agent or "unknown")
    base: Dict[str, Any] = {
        "agent.name": resolved_agent,
        "role": normalize_role(role or resolved_agent),
    }
    if model:
        base["gen_ai.request.model"] = str(model)
    if provider:
        base["gen_ai.system"] = str(provider)
    if stream:
        base["stream"] = str(stream)
    if project:
        base["project"] = str(project)
    if entrypoint:
        base["entrypoint"] = str(entrypoint)
    if pipeline:
        base["pipeline"] = str(pipeline)
    if stage:
        base["stage"] = str(stage)
    return base


class MetricsRecorder:
    """Records LLM, invocation, tool, and pipeline metrics on an OTel meter."""

    def __init__(
        self,
        *,
        meter: Any = None,
        endpoint: Optional[str] = None,
        service_name: str = DEFAULT_SERVICE_NAME,
        enabled: Optional[bool] = None,
    ) -> None:
        self._meter = meter
        self._endpoint = endpoint or os.environ.get(
            "AGENTIC_OTEL_ENDPOINT", DEFAULT_OTLP_ENDPOINT
        )
        self._service_name = service_name
        self._enabled = otel_enabled() if enabled is None else bool(enabled)
        self._instruments: Optional[Dict[str, Any]] = None
        self._instruments_lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return self._enabled and (self._meter is not None or _METRICS_AVAILABLE)

    def _get_meter(self) -> Any:
        if self._meter is not None:
            return self._meter
        if not self.enabled:
            return None
        _configure_global_meter_provider(self._endpoint, self._service_name)
        try:
            self._meter = otel_metrics.get_meter("agentic.telemetry")
        except Exception:  # noqa: BLE001
            self._meter = None
        return self._meter

    def _get_instruments(self) -> Optional[Dict[str, Any]]:
        if self._instruments is not None:
            return self._instruments
        with self._instruments_lock:
            if self._instruments is not None:
                return self._instruments
            meter = self._get_meter()
            if meter is None:
                return None
            try:
                self._instruments = self._create_instruments(meter)
            except Exception:  # noqa: BLE001
                self._instruments = None
            return self._instruments

    @staticmethod
    def _create_instruments(meter: Any) -> Dict[str, Any]:
        def counter(name: str, unit: str, description: str) -> Any:
            return meter.create_counter(name, unit=unit, description=description)

        def histogram(name: str, unit: str, description: str) -> Any:
            return meter.create_histogram(name, unit=unit, description=description)

        return {
            # Existing LLM instruments (backwards compatible).
            "tokens": counter("llm.tokens", "{token}", "LLM token usage by token type"),
            "duration": histogram(
                "llm.request.duration", "s", "LLM request latency"
            ),
            "requests": counter("llm.request.count", "{request}", "LLM request outcomes"),
            # New LLM instruments.
            "request_tokens": histogram(
                "llm.request.tokens", "{token}", "Token usage per LLM request"
            ),
            "parse_error": counter(
                "llm.parse_error", "{request}", "Structured-output parse failures"
            ),
            # Invocation instruments.
            "invocation_count": counter(
                "agent.invocation.count", "{invocation}", "Role invocation outcomes"
            ),
            "invocation_duration": histogram(
                "agent.invocation.duration", "s", "Role invocation wall-clock duration"
            ),
            "invocation_tokens": histogram(
                "agent.invocation.tokens", "{token}", "Token usage per invocation"
            ),
            "invocation_llm_requests": histogram(
                "agent.invocation.llm_requests",
                "{request}",
                "LLM requests per invocation",
            ),
            "invocation_tool_calls": histogram(
                "agent.invocation.tool_calls", "{call}", "Tool calls per invocation"
            ),
            # Tool instruments.
            "tool_call_count": counter(
                "tool.call.count", "{call}", "Tool call outcomes by role and tool"
            ),
            "tool_call_duration": histogram(
                "tool.call.duration", "s", "Tool call latency by tool"
            ),
            "tool_call_result_bytes": histogram(
                "tool.call.result_bytes", "By", "Serialized tool result size"
            ),
            "tool_loop_budget_exceeded": counter(
                "tool.loop.budget_exceeded",
                "{invocation}",
                "Invocations that exhausted their tool-round budget",
            ),
            # Error, retry, and pipeline instruments.
            "agent_error_count": counter(
                "agent.error.count", "{error}", "Errors by role and bounded error type"
            ),
            "pipeline_run_count": counter(
                "pipeline.run.count", "{run}", "Pipeline run outcomes"
            ),
            "pipeline_run_duration": histogram(
                "pipeline.run.duration", "s", "Pipeline run wall-clock duration"
            ),
            "stage_run_count": counter(
                "stage.run.count", "{run}", "Pipeline stage run outcomes"
            ),
            "stage_run_duration": histogram(
                "stage.run.duration", "s", "Pipeline stage wall-clock duration"
            ),
            "retry_count": counter(
                "retry.count", "{retry}", "Retries by role, stage, and reason"
            ),
            "review_decision_count": counter(
                "review.decision.count",
                "{decision}",
                "Reviewer approve/reject decisions",
            ),
            "merge_result_count": counter(
                "merge.result.count",
                "{merge}",
                "Merge attempt outcomes",
            ),
            "repo_ingestion_items": counter(
                "repo_ingestion.items",
                "{item}",
                "Repository ingestion file/folder outcomes",
            ),
            "orchestrator_iterations": histogram(
                "orchestrator.iterations",
                "{iteration}",
                "Orchestrator loop iterations per run",
            ),
            "orchestrator_stop_reason": counter(
                "orchestrator.stop_reason",
                "{run}",
                "Why an orchestrator run stopped",
            ),
            "orchestrator_pending_tasks": histogram(
                "orchestrator.pending_tasks",
                "{task}",
                "Pending tasks observed per orchestrator iteration",
            ),
        }

    def _safe_recording(self, fn) -> None:
        try:
            instruments = self._get_instruments()
            if instruments is None:
                return
            fn(instruments)
        except Exception:  # noqa: BLE001 - metrics must never break callers
            return

    # -- LLM requests ----------------------------------------------------

    def record_llm_request(
        self,
        *,
        agent: str,
        model: Optional[str] = None,
        provider: Optional[str] = None,
        stream: Optional[str] = None,
        project: Optional[str] = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cached_tokens: int = 0,
        duration_ms: Optional[float] = None,
        status: str = "ok",
        role: Optional[str] = None,
        entrypoint: Optional[str] = None,
        pipeline: Optional[str] = None,
        stage: Optional[str] = None,
        error: Optional[str] = None,
    ) -> None:
        """Record token counts, latency, and outcome for one LLM request."""
        base = _base_attributes(
            agent=agent,
            role=role,
            model=model,
            provider=provider,
            stream=stream,
            project=project,
            entrypoint=entrypoint,
            pipeline=pipeline,
            stage=stage,
        )

        def _record(instruments: Dict[str, Any]) -> None:
            for token_type, value in (
                ("input", input_tokens),
                ("output", output_tokens),
                ("cached", cached_tokens),
            ):
                if not value:
                    continue
                attributes = {**base, "gen_ai.token.type": token_type}
                instruments["tokens"].add(int(value), attributes)
                instruments["request_tokens"].record(float(value), attributes)
            if duration_ms is not None:
                instruments["duration"].record(float(duration_ms) / 1000.0, base)
            request_attrs = {**base, "status": status}
            if status != "ok":
                error_type = classify_error(error) if error else "unknown"
                request_attrs["error.type"] = error_type
                instruments["agent_error_count"].add(1, {**base, "error.type": error_type})
            instruments["requests"].add(1, request_attrs)

        self._safe_recording(_record)

    # -- invocations -----------------------------------------------------

    def record_invocation(
        self,
        *,
        agent: str,
        role: Optional[str] = None,
        model: Optional[str] = None,
        provider: Optional[str] = None,
        stream: Optional[str] = None,
        project: Optional[str] = None,
        entrypoint: Optional[str] = None,
        pipeline: Optional[str] = None,
        stage: Optional[str] = None,
        duration_ms: Optional[float] = None,
        status: str = "ok",
        llm_requests: int = 0,
        tool_calls: int = 0,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cached_tokens: int = 0,
        total_tokens: int = 0,
        error: Optional[str] = None,
    ) -> None:
        """Record aggregates for one completed role invocation."""
        base = _base_attributes(
            agent=agent,
            role=role,
            model=model,
            provider=provider,
            stream=stream,
            project=project,
            entrypoint=entrypoint,
            pipeline=pipeline,
            stage=stage,
        )
        resolved_total = int(total_tokens or 0)
        if not resolved_total and (input_tokens or output_tokens):
            resolved_total = int(input_tokens or 0) + int(output_tokens or 0)

        def _record(instruments: Dict[str, Any]) -> None:
            status_attrs = {**base, "status": status}
            instruments["invocation_count"].add(1, status_attrs)
            if duration_ms is not None:
                instruments["invocation_duration"].record(
                    float(duration_ms) / 1000.0, status_attrs
                )
            for token_type, value in (
                ("input", input_tokens),
                ("output", output_tokens),
                ("cached", cached_tokens),
                ("total", resolved_total),
            ):
                if value:
                    instruments["invocation_tokens"].record(
                        float(value), {**base, "gen_ai.token.type": token_type}
                    )
            if llm_requests:
                instruments["invocation_llm_requests"].record(
                    float(llm_requests), status_attrs
                )
            if tool_calls:
                instruments["invocation_tool_calls"].record(
                    float(tool_calls), status_attrs
                )
            if status != "ok":
                error_type = classify_error(error) if error else "unknown"
                instruments["agent_error_count"].add(1, {**base, "error.type": error_type})

        self._safe_recording(_record)

    # -- tools -----------------------------------------------------------

    def record_tool_call(
        self,
        *,
        agent: str,
        tool: str,
        role: Optional[str] = None,
        stream: Optional[str] = None,
        project: Optional[str] = None,
        entrypoint: Optional[str] = None,
        pipeline: Optional[str] = None,
        stage: Optional[str] = None,
        duration_ms: Optional[float] = None,
        status: str = "ok",
        result_bytes: Optional[int] = None,
        error: Optional[str] = None,
        error_type: Optional[str] = None,
    ) -> None:
        """Record one tool call outcome, latency, and result size."""
        base = _base_attributes(
            agent=agent,
            role=role,
            stream=stream,
            project=project,
            entrypoint=entrypoint,
            pipeline=pipeline,
            stage=stage,
        )
        base["tool.name"] = str(tool or "unknown")

        def _record(instruments: Dict[str, Any]) -> None:
            attrs = {**base, "status": status}
            if status != "ok":
                resolved_error_type = error_type or classify_error(error)
                attrs["error.type"] = resolved_error_type
                instruments["agent_error_count"].add(
                    1, {**base, "error.type": resolved_error_type}
                )
            instruments["tool_call_count"].add(1, attrs)
            if duration_ms is not None:
                instruments["tool_call_duration"].record(
                    float(duration_ms) / 1000.0, attrs
                )
            if result_bytes is not None:
                instruments["tool_call_result_bytes"].record(
                    float(result_bytes), {**base, "status": status}
                )

        self._safe_recording(_record)

    def record_budget_exceeded(
        self,
        *,
        agent: str,
        role: Optional[str] = None,
        project: Optional[str] = None,
        entrypoint: Optional[str] = None,
        pipeline: Optional[str] = None,
    ) -> None:
        """Record an invocation that exhausted its tool-round budget."""
        base = _base_attributes(
            agent=agent,
            role=role,
            project=project,
            entrypoint=entrypoint,
            pipeline=pipeline,
        )
        self._safe_recording(
            lambda instruments: instruments["tool_loop_budget_exceeded"].add(1, base)
        )

    def record_parse_error(
        self,
        *,
        agent: str,
        role: Optional[str] = None,
        stage: Optional[str] = None,
        pipeline: Optional[str] = None,
        project: Optional[str] = None,
    ) -> None:
        """Record a structured-output parse failure."""
        base = _base_attributes(
            agent=agent,
            role=role,
            stage=stage,
            pipeline=pipeline,
            project=project,
        )
        self._safe_recording(
            lambda instruments: instruments["parse_error"].add(1, base)
        )

    def record_review_decision(
        self,
        *,
        agent: str,
        decision: str,
        role: Optional[str] = None,
        model: Optional[str] = None,
        project: Optional[str] = None,
        pipeline: Optional[str] = None,
    ) -> None:
        """Record one reviewer approve/reject decision."""
        base = _base_attributes(
            agent=agent,
            role=role or "reviewer",
            model=model,
            project=project,
            pipeline=pipeline,
        )
        base["decision"] = str(decision or "reject")
        self._safe_recording(
            lambda instruments: instruments["review_decision_count"].add(1, base)
        )

    def record_merge_result(
        self,
        *,
        agent: str,
        merged: bool,
        role: Optional[str] = None,
        project: Optional[str] = None,
        pipeline: Optional[str] = None,
    ) -> None:
        """Record one merge attempt outcome."""
        base = _base_attributes(
            agent=agent,
            role=role or "merge",
            project=project,
            pipeline=pipeline,
        )
        base["merged"] = "true" if merged else "false"
        self._safe_recording(
            lambda instruments: instruments["merge_result_count"].add(1, base)
        )

    def record_ingestion_items(
        self,
        *,
        agent: str,
        stage: str,
        outcome: str,
        count: int = 1,
        project: Optional[str] = None,
        pipeline: Optional[str] = None,
    ) -> None:
        """Record processed/skipped/oversized ingestion item counts."""
        if not count:
            return
        base = _base_attributes(
            agent=agent,
            role="file_summary",
            project=project,
            pipeline=pipeline,
            stage=stage,
        )
        base["outcome"] = str(outcome or "unknown")
        self._safe_recording(
            lambda instruments: instruments["repo_ingestion_items"].add(int(count), base)
        )

    def record_orchestrator_run(
        self,
        *,
        project: Optional[str] = None,
        iterations: Optional[int] = None,
        stop_reason: Optional[str] = None,
        agent: str = "orchestrator",
    ) -> None:
        """Record orchestrator loop depth, stop reason, and pending backlog."""
        base = _base_attributes(
            agent=agent, role="orchestrator", project=project, pipeline="orchestrator"
        )

        def _record(instruments: Dict[str, Any]) -> None:
            if iterations is not None:
                instruments["orchestrator_iterations"].record(
                    float(iterations), base
                )
            if stop_reason:
                instruments["orchestrator_stop_reason"].add(
                    1, {**base, "stop_reason": str(stop_reason)}
                )

        self._safe_recording(_record)

    def record_pending_tasks(
        self,
        *,
        count: int,
        project: Optional[str] = None,
        agent: str = "orchestrator",
    ) -> None:
        """Record the pending task count observed in one orchestrator iteration."""
        base = _base_attributes(
            agent=agent, role="orchestrator", project=project, pipeline="orchestrator"
        )
        self._safe_recording(
            lambda instruments: instruments["orchestrator_pending_tasks"].record(
                float(count), base
            )
        )

    def record_retry(
        self,
        *,
        agent: str,
        role: Optional[str] = None,
        stage: Optional[str] = None,
        pipeline: Optional[str] = None,
        reason: Optional[str] = None,
    ) -> None:
        """Record a retry attempt."""
        base = _base_attributes(
            agent=agent,
            role=role,
            stage=stage,
            pipeline=pipeline,
        )
        if reason:
            base["reason"] = str(reason)
        self._safe_recording(
            lambda instruments: instruments["retry_count"].add(1, base)
        )

    def record_error(
        self,
        *,
        agent: str,
        error: Any,
        role: Optional[str] = None,
        stage: Optional[str] = None,
        pipeline: Optional[str] = None,
        project: Optional[str] = None,
    ) -> None:
        """Record a classified error."""
        base = _base_attributes(
            agent=agent,
            role=role,
            stage=stage,
            pipeline=pipeline,
            project=project,
        )
        error_type = classify_error(error)
        self._safe_recording(
            lambda instruments: instruments["agent_error_count"].add(
                1, {**base, "error.type": error_type}
            )
        )

    # -- pipelines and stages --------------------------------------------

    def record_pipeline_run(
        self,
        *,
        pipeline: str,
        agent: Optional[str] = None,
        project: Optional[str] = None,
        duration_ms: Optional[float] = None,
        status: str = "ok",
    ) -> None:
        """Record one pipeline run outcome and duration."""
        base = _base_attributes(
            agent=agent or pipeline,
            pipeline=pipeline,
            project=project,
            entrypoint=pipeline,
        )
        resolved_agent = agent or pipeline

        def _record(instruments: Dict[str, Any]) -> None:
            attrs = {**base, "status": status}
            instruments["pipeline_run_count"].add(1, attrs)
            if duration_ms is not None:
                instruments["pipeline_run_duration"].record(
                    float(duration_ms) / 1000.0, attrs
                )
            if status != "ok":
                instruments["agent_error_count"].add(
                    1,
                    _base_attributes(
                        agent=resolved_agent, pipeline=pipeline, project=project
                    )
                    | {"error.type": "unknown"},
                )

        self._safe_recording(_record)

    def record_stage_run(
        self,
        *,
        pipeline: str,
        stage: str,
        agent: Optional[str] = None,
        project: Optional[str] = None,
        duration_ms: Optional[float] = None,
        status: str = "ok",
    ) -> None:
        """Record one pipeline stage outcome and duration."""
        base = _base_attributes(
            agent=agent or pipeline,
            pipeline=pipeline,
            stage=stage,
            project=project,
            entrypoint=pipeline,
        )

        def _record(instruments: Dict[str, Any]) -> None:
            attrs = {**base, "status": status}
            instruments["stage_run_count"].add(1, attrs)
            if duration_ms is not None:
                instruments["stage_run_duration"].record(
                    float(duration_ms) / 1000.0, attrs
                )

        self._safe_recording(_record)

    # -- lifecycle -------------------------------------------------------

    def flush(self, timeout_millis: int = 2_000) -> None:
        """Force-flush the injected or global meter provider (best-effort)."""
        meter = self._meter
        provider = getattr(meter, "_provider", None) or _METER_PROVIDER
        if provider is None:
            return
        try:
            provider.force_flush(timeout_millis)
        except Exception:  # noqa: BLE001
            pass

    def shutdown(self) -> None:
        """Shut down the global meter provider (best-effort)."""
        shutdown_metrics()


__all__ = [
    "DEFAULT_METRICS_EXPORT_INTERVAL_MS",
    "EXPORT_INTERVAL_ENV",
    "MetricsRecorder",
    "SERVICE_NAMESPACE",
    "flush_metrics",
    "shutdown_metrics",
]
