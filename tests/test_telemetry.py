"""Tests for injectable telemetry, LLM request capture, and token accounting."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from langchain_core.messages import AIMessage  # noqa: E402

from logger.sinks import LokiSink, TelemetrySink  # noqa: E402
from logger.telemetry import TelemetryLogger  # noqa: E402
from logger.tokens import TokenUsage, extract_token_usage  # noqa: E402
from logger.tracer import reset_trace_context  # noqa: E402
from model_factory import ModelBacked  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_trace_context():
    reset_trace_context()
    yield
    reset_trace_context()


class RecordingSink(TelemetrySink):
    """Collects emitted records in memory."""

    def __init__(self) -> None:
        self.records: List[Dict[str, Any]] = []

    def emit(self, record: Dict[str, Any]) -> bool:
        self.records.append(record)
        return True

    def events(self, name: str) -> List[Dict[str, Any]]:
        return [r for r in self.records if r.get("event") == name]


class RecordingTelemetry(TelemetryLogger):
    """Concrete in-memory telemetry logger for unit tests."""

    def __init__(self, sink: RecordingSink, **kwargs) -> None:
        super().__init__(**kwargs)
        self._sink = sink

    def emit(self, record: Dict[str, Any]) -> bool:
        return self._sink.emit(record)


class UsageModel:
    """Fake model that returns a message carrying usage metadata."""

    model_name = "deepseek-chat"

    def __init__(self) -> None:
        self.calls = 0

    def invoke(self, messages, **kwargs):
        self.calls += 1
        return AIMessage(
            content="the answer",
            usage_metadata={
                "input_tokens": 120,
                "output_tokens": 30,
                "total_tokens": 150,
                "input_token_details": {"cache_read": 64},
            },
            response_metadata={"model_name": "deepseek-chat"},
        )


def _telemetry(sink: RecordingSink) -> TelemetryLogger:
    return RecordingTelemetry(sink, enabled=True)


def test_extract_token_usage_from_usage_metadata():
    response = UsageModel().invoke([])
    usage = extract_token_usage(response)
    assert usage == TokenUsage(
        input_tokens=120,
        output_tokens=30,
        total_tokens=150,
        cached_tokens=64,
        model="deepseek-chat",
        provider=None,
    )


def test_extract_token_usage_from_openai_token_usage():
    class Response:
        response_metadata = {
            "token_usage": {
                "prompt_tokens": 10,
                "completion_tokens": 5,
                "total_tokens": 15,
            }
        }

    usage = extract_token_usage(Response())
    assert usage.input_tokens == 10
    assert usage.output_tokens == 5
    assert usage.total_tokens == 15


def test_extract_token_usage_handles_plain_string_and_none():
    assert not extract_token_usage("not a message").has_usage
    assert not extract_token_usage(None).has_usage


def test_wrap_model_records_llm_request_with_tokens():
    sink = RecordingSink()
    telemetry = _telemetry(sink)
    wrapped = telemetry.wrap_model(UsageModel(), agent="worker_agent", project="p1")
    wrapped.invoke(["hello"])

    requests = sink.events("llm_request")
    assert len(requests) == 1
    record = requests[0]
    assert record["agent"] == "worker_agent"
    assert record["project"] == "p1"
    assert record["input_tokens"] == 120
    assert record["output_tokens"] == 30
    assert record["total_tokens"] == 150
    assert record["cached_tokens"] == 64
    assert record["model"] == "deepseek-chat"
    assert record["response"] == "the answer"
    assert record["duration_ms"] >= 0


def test_invoke_model_does_not_leak_record_fields_to_model():
    sink = RecordingSink()
    telemetry = _telemetry(sink)

    class StrictModel:
        model_name = "strict"

        def invoke(self, messages, **kwargs):
            if kwargs:
                raise TypeError(f"unexpected kwargs: {sorted(kwargs)}")
            return AIMessage(
                content="ok",
                usage_metadata={"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
            )

    response = telemetry.invoke_model(
        StrictModel(),
        ["hi"],
        agent="file_summary",
        project="p1",
        record_fields={"stage": "file_memory"},
    )
    assert response.content == "ok"
    request = sink.events("llm_request")[0]
    assert request["stage"] == "file_memory"
    assert request["total_tokens"] == 2


def test_wrap_model_records_error_and_reraises():
    sink = RecordingSink()
    telemetry = _telemetry(sink)

    class BoomModel:
        model_name = "boom-model"

        def invoke(self, messages, **kwargs):
            raise RuntimeError("provider down")

    with pytest.raises(RuntimeError):
        telemetry.wrap_model(BoomModel(), agent="review_agent").invoke(["hi"])

    requests = sink.events("llm_request")
    assert len(requests) == 1
    assert "provider down" in requests[0]["error"]
    assert requests[0]["level"] == "error"


def test_wrap_model_is_idempotent_no_double_logging():
    sink = RecordingSink()
    telemetry = _telemetry(sink)
    base = UsageModel()
    first = telemetry.wrap_model(base, agent="repo_ingestion")
    second = telemetry.wrap_model(first, agent="file_summary")
    assert second is first
    second.invoke(["hi"])
    assert len(sink.events("llm_request")) == 1


def test_model_backed_wraps_injected_model_for_telemetry():
    sink = RecordingSink()
    telemetry = _telemetry(sink)

    class Agent(ModelBacked):
        def __init__(self) -> None:
            self._set_model(UsageModel(), None)
            self._set_telemetry(telemetry, agent="task_groomer")

    model = Agent().model
    model.invoke(["go"])
    requests = sink.events("llm_request")
    assert len(requests) == 1
    assert requests[0]["agent"] == "task_groomer"


def test_loki_sink_pushes_agent_label(tmp_path, monkeypatch):
    captured: Dict[str, Any] = {}

    class FakeResponse:
        status = 204

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["body"] = json.loads(request.data.decode("utf-8"))
        return FakeResponse()

    import logger.sinks as sinks_module

    monkeypatch.setattr(sinks_module, "urlopen", fake_urlopen)
    sink = LokiSink("http://loki.test:3100")
    sink._available = True
    ok = sink.emit(
        {
            "event": "llm_request",
            "agent": "worker_agent",
            "component": "worker",
            "project": "p1",
            "total_tokens": 12,
        }
    )
    assert ok is True
    stream = captured["body"]["streams"][0]["stream"]
    assert stream["app"] == "agentic"
    assert stream["agent"] == "worker_agent"
    assert stream["component"] == "worker"
    assert stream["project"] == "p1"
    line = json.loads(captured["body"]["streams"][0]["values"][0][1])
    assert "agent" not in line  # labels are not duplicated in the body
    assert line["total_tokens"] == 12


def test_log_uses_default_stream_when_none_given():
    sink = RecordingSink()
    telemetry = RecordingTelemetry(
        sink, default_agent="review_agent", default_stream="review_agent"
    )
    telemetry.log("pipeline_complete", project="agentic")
    record = sink.events("pipeline_complete")[0]
    assert record["stream"] == "review_agent"
    assert record["component"] == "review_agent"
    assert record["agent"] == "review_agent"


def test_explicit_stream_overrides_default_stream():
    sink = RecordingSink()
    telemetry = RecordingTelemetry(sink, default_stream="orchestrator")
    telemetry.log("pipeline_complete", stream="repo_ingestion")
    record = sink.events("pipeline_complete")[0]
    assert record["stream"] == "repo_ingestion"
    assert record["component"] == "repo_ingestion"


def test_records_carry_only_otel_trace_and_span_identity(monkeypatch):
    monkeypatch.setenv(
        "TRACEPARENT",
        "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
    )
    sink = RecordingSink()
    telemetry = RecordingTelemetry(sink)
    telemetry.log("pipeline_start", project="agentic")
    record = sink.events("pipeline_start")[0]
    assert record["trace_id"] == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert record["span_id"]
    assert "thread_id" not in record
    assert "conversation_thread_id" not in record
    assert "otel_span_id" not in record


def test_trace_id_is_created_and_exported_for_child_processes(monkeypatch):
    import os

    monkeypatch.delenv("TRACEPARENT", raising=False)
    monkeypatch.delenv("TRACESTATE", raising=False)
    sink = RecordingSink()
    telemetry = RecordingTelemetry(sink)
    trace_id = telemetry.trace_id
    assert trace_id and len(trace_id) == 32
    assert os.environ["TRACEPARENT"].split("-")[1] == trace_id


def test_trace_id_is_inherited_from_traceparent(monkeypatch):
    monkeypatch.setenv(
        "TRACEPARENT",
        "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01",
    )
    sink = RecordingSink()
    telemetry = RecordingTelemetry(sink)
    assert telemetry.trace_id == "0af7651916cd43dd8448eb211c80319c"


def test_trace_id_from_traceparent_rejects_invalid_values():
    from logger.tracer import trace_id_from_traceparent

    assert trace_id_from_traceparent("bad") is None
    assert trace_id_from_traceparent("00-" + "0" * 32 + "-abc-01") is None
    assert (
        trace_id_from_traceparent("00-0AF7651916CD43DD8448EB211C80319C-abc-01")
        == "0af7651916cd43dd8448eb211c80319c"
    )


def test_llm_request_records_model_name_attribute():
    sink = RecordingSink()
    telemetry = RecordingTelemetry(sink)
    telemetry.record_llm_request(
        agent="file_summary",
        model=type("M", (), {"model_name": "deepseek-flash"})(),
        prompt=["hi"],
        response=AIMessage(
            content="ok",
            usage_metadata={"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
        ),
    )
    record = sink.events("llm_request")[0]
    assert record["model"] == "deepseek-flash"


class _RecordingInstrument:
    def __init__(self, name):
        self.name = name
        self.adds = []
        self.recorded = []

    def add(self, value, attributes=None, **kwargs):
        self.adds.append((value, dict(attributes or {})))

    def record(self, value, attributes=None, **kwargs):
        self.recorded.append((value, dict(attributes or {})))


class _RecordingMeter:
    def __init__(self):
        self.instruments = {}

    def create_counter(self, name, **kwargs):
        return self.instruments.setdefault(name, _RecordingInstrument(name))

    def create_histogram(self, name, **kwargs):
        return self.instruments.setdefault(name, _RecordingInstrument(name))


def test_llm_request_emits_token_and_latency_metrics():
    from logger.metrics import MetricsRecorder

    meter = _RecordingMeter()
    metrics = MetricsRecorder(meter=meter, enabled=True)
    sink = RecordingSink()
    telemetry = RecordingTelemetry(sink)
    telemetry._metrics = metrics
    telemetry.record_llm_request(
        agent="file_summary",
        model=type("M", (), {"model_name": "deepseek-flash"})(),
        prompt=["hi"],
        response=AIMessage(
            content="ok",
            usage_metadata={
                "input_tokens": 100,
                "output_tokens": 20,
                "total_tokens": 120,
                "input_token_details": {"cache_read": 40},
            },
            response_metadata={"model_name": "deepseek-flash"},
        ),
        duration_ms=250.0,
        stream="repo_ingestion",
        project="agentic",
    )
    tokens = meter.instruments["llm.tokens"]
    counts = {
        attrs["gen_ai.token.type"]: value for value, attrs in tokens.adds
    }
    assert counts == {"input": 100, "output": 20, "cached": 40}
    assert tokens.adds[0][1]["gen_ai.request.model"] == "deepseek-flash"
    assert tokens.adds[0][1]["agent.name"] == "file_summary"
    assert tokens.adds[0][1]["stream"] == "repo_ingestion"
    duration = meter.instruments["llm.request.duration"].recorded[0]
    assert duration[0] == pytest.approx(0.25)
    assert duration[1]["project"] == "agentic"
    requests = meter.instruments["llm.request.count"].adds[0]
    assert requests[0] == 1
    assert requests[1]["status"] == "ok"


def test_llm_request_error_is_counted_with_error_status():
    from logger.metrics import MetricsRecorder

    meter = _RecordingMeter()
    sink = RecordingSink()
    telemetry = RecordingTelemetry(sink)
    telemetry._metrics = MetricsRecorder(meter=meter, enabled=True)
    telemetry.record_llm_request(
        agent="review_agent",
        model="deepseek-flash",
        error="provider down",
        duration_ms=10.0,
    )
    assert meter.instruments["llm.request.count"].adds[0][1]["status"] == "error"
    tokens = meter.instruments.get("llm.tokens")
    assert tokens is None or not tokens.adds


def test_no_global_telemetry_singleton():
    import logger.telemetry as telemetry_module

    assert not hasattr(telemetry_module, "get_telemetry")
    assert not hasattr(telemetry_module, "set_telemetry")


def test_instrumented_model_bind_tools_keeps_instrumentation():
    """Bound models must still record llm_request, not fall through __getattr__."""
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.outputs import ChatGeneration, ChatResult
    from langchain_core.tools import tool

    from logger.telemetry import InstrumentedModel

    class _ToolModel(BaseChatModel):
        @property
        def _llm_type(self) -> str:
            return "tool-model"

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            return ChatResult(
                generations=[ChatGeneration(message=AIMessage(content="ok"))]
            )

        def bind_tools(self, tools, **kwargs):
            return self.bind(tools=list(tools))

    @tool("noop")
    def noop() -> str:
        """Do nothing."""
        return "ok"

    sink = RecordingSink()
    telemetry = _telemetry(sink)
    wrapped = telemetry.wrap_model(_ToolModel(), agent="worker_agent")

    bound = wrapped.bind_tools([noop])

    assert isinstance(bound, InstrumentedModel)
    bound.invoke([("human", "hi")])
    assert len(sink.events("llm_request")) == 1
