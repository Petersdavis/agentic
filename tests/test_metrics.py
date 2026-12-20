"""Tests for the telemetry invocation contract (ADR 0009).

Locks down the business requirements dashboards depend on:

* a closed role set with alias normalization;
* one invocation record per role execution with summed token totals,
  LLM request count, and tool call count;
* ordered tool-call fields on the log body;
* low-cardinality metric attributes (no invocation id, prompt, or args).
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from langchain_core.messages import AIMessage  # noqa: E402

from logger.invocation import (  # noqa: E402
    ERROR_TYPES,
    ROLE_VALUES,
    classify_error,
    current_invocation_id,
    normalize_role,
)
from logger.metrics import MetricsRecorder  # noqa: E402
from logger.sinks import LokiSink  # noqa: E402
from logger.telemetry import TelemetryLogger  # noqa: E402
from logger.tracer import reset_trace_context  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_trace_context():
    reset_trace_context()
    yield
    reset_trace_context()


class RecordingSink:
    def __init__(self) -> None:
        self.records: List[Dict[str, Any]] = []

    def emit(self, record: Dict[str, Any]) -> bool:
        self.records.append(record)
        return True

    def events(self, name: str) -> List[Dict[str, Any]]:
        return [r for r in self.records if r.get("event") == name]


class RecordingTelemetry(TelemetryLogger):
    def __init__(self, sink: RecordingSink, **kwargs) -> None:
        super().__init__(**kwargs)
        self._sink = sink

    def emit(self, record: Dict[str, Any]) -> bool:
        return self._sink.emit(record)


class _Instrument:
    def __init__(self, name: str) -> None:
        self.name = name
        self.adds: List[tuple] = []
        self.recorded: List[tuple] = []

    def add(self, value, attributes=None, **kwargs):
        self.adds.append((value, dict(attributes or {})))

    def record(self, value, attributes=None, **kwargs):
        self.recorded.append((value, dict(attributes or {})))


class _Meter:
    def __init__(self) -> None:
        self.instruments: Dict[str, _Instrument] = {}

    def create_counter(self, name, **kwargs):
        return self.instruments.setdefault(name, _Instrument(name))

    def create_histogram(self, name, **kwargs):
        return self.instruments.setdefault(name, _Instrument(name))


def _telemetry(sink: RecordingSink, meter: _Meter) -> RecordingTelemetry:
    telemetry = RecordingTelemetry(sink, enabled=True)
    telemetry._metrics = MetricsRecorder(meter=meter, enabled=True)
    return telemetry


def test_normalize_role_maps_aliases_and_unknowns():
    assert normalize_role("worker_agent") == "worker"
    assert normalize_role("review_agent") == "reviewer"
    assert normalize_role("merge_agent") == "merge"
    assert normalize_role("task_manager") == "task_manager"
    assert normalize_role("task_manager.agents.md") == "task_manager"
    assert normalize_role("repo_ingestion") == "file_summary"
    assert normalize_role("something-new") == "other"
    assert normalize_role(None) == "other"
    for alias in ("worker_agent", "review_agent", "master", "expound"):
        assert normalize_role(alias) in ROLE_VALUES


def test_classify_error_is_bounded():
    assert classify_error("tool loop exceeded 100 round(s)") == "budget_exceeded"
    assert classify_error(RuntimeError("provider down")) == "provider_error"
    assert classify_error("Tool 'x' is not available yet.") == "unknown_tool"
    assert classify_error("context length exceeded") == "context_limit"
    assert classify_error("weird failure") == "unknown"
    assert classify_error(None) == "unknown"
    assert classify_error("weird failure") in ERROR_TYPES


def test_invocation_sums_requests_tokens_tools_and_emits_metrics():
    sink = RecordingSink()
    meter = _Meter()
    telemetry = _telemetry(sink, meter)

    def _response(input_tokens: int, output_tokens: int):
        return AIMessage(
            content="reply",
            usage_metadata={
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "total_tokens": input_tokens + output_tokens,
            },
        )

    with telemetry.invocation(
        role="worker",
        agent="worker_agent",
        project="agentic",
        entrypoint="worker_agent",
        pipeline="worker_agent",
        stage="execute",
    ) as context:
        assert current_invocation_id() == context.invocation_id
        telemetry.record_llm_request(
            agent="worker_agent",
            model="deepseek-flash",
            prompt=["hi"],
            response=_response(100, 20),
            duration_ms=50.0,
            project="agentic",
        )
        telemetry.record_tool_call(
            agent="worker_agent",
            tool="bash",
            args={"command": "ls"},
            result="file.txt",
            duration_ms=5.0,
            round_index=0,
            call_index=0,
        )
        telemetry.record_llm_request(
            agent="worker_agent",
            model="deepseek-flash",
            prompt=["again"],
            response=_response(60, 10),
            duration_ms=40.0,
            project="agentic",
        )

    assert current_invocation_id() is None
    completion = sink.events("invocation_complete")[0]
    assert completion["role"] == "worker"
    assert completion["invocation_id"].startswith("inv_")
    assert completion["llm_requests"] == 2
    assert completion["tool_calls"] == 1
    assert completion["input_tokens"] == 160
    assert completion["output_tokens"] == 30
    assert completion["total_tokens"] == 190
    assert completion["status"] == "ok"
    assert completion["pipeline"] == "worker_agent"
    assert completion["stage"] == "execute"

    inv_count = meter.instruments["agent.invocation.count"].adds[0]
    assert inv_count[1]["role"] == "worker"
    assert inv_count[1]["status"] == "ok"
    token_hist = meter.instruments["agent.invocation.tokens"].recorded
    assert {attrs["gen_ai.token.type"]: value for value, attrs in token_hist} == {
        "input": 160.0,
        "output": 30.0,
        "total": 190.0,
    }
    tool_hist = meter.instruments["agent.invocation.tool_calls"].recorded[0]
    assert tool_hist[0] == 1.0
    assert tool_hist[1]["role"] == "worker"


def test_tool_call_log_carries_ordering_and_low_cardinality_metrics():
    sink = RecordingSink()
    meter = _Meter()
    telemetry = _telemetry(sink, meter)

    with telemetry.invocation(role="orchestrator", agent="orchestrator"):
        telemetry.record_tool_call(
            agent="orchestrator",
            tool="get_plan",
            args={"plan_id": "p1"},
            result="ok",
            duration_ms=12.5,
            round_index=1,
            call_index=2,
            sequence=3,
        )

    tool_record = sink.events("tool_call")[0]
    assert tool_record["round_index"] == 1
    assert tool_record["call_index"] == 2
    assert tool_record["sequence"] == 3
    assert tool_record["invocation_id"].startswith("inv_")
    assert tool_record["result_bytes"] == 2

    attrs = meter.instruments["tool.call.count"].adds[0][1]
    assert attrs["role"] == "orchestrator"
    assert attrs["tool.name"] == "get_plan"
    assert attrs["status"] == "ok"
    for forbidden in ("invocation_id", "run_id", "args", "result", "prompt"):
        assert forbidden not in attrs


def test_invocation_error_sets_error_status_and_type():
    sink = RecordingSink()
    meter = _Meter()
    telemetry = _telemetry(sink, meter)

    with pytest.raises(RuntimeError):
        with telemetry.invocation(role="reviewer", agent="review_agent"):
            telemetry.record_llm_request(
                agent="review_agent",
                model="deepseek-flash",
                prompt=["hi"],
                error="rate limit exceeded",
                duration_ms=10.0,
            )
            raise RuntimeError("rate limit exceeded")

    completion = sink.events("invocation_complete")[0]
    assert completion["status"] == "error"
    assert completion["error_type"] == "rate_limit"
    attrs = meter.instruments["agent.invocation.count"].adds[0][1]
    assert attrs["status"] == "error"
    assert meter.instruments["agent.error.count"].adds[0][1]["error.type"] == "rate_limit"


def test_nested_invocations_restore_parent_context():
    sink = RecordingSink()
    meter = _Meter()
    telemetry = _telemetry(sink, meter)

    with telemetry.invocation(role="orchestrator", agent="orchestrator") as outer:
        with telemetry.invocation(role="task_manager", agent="task_manager") as inner:
            assert current_invocation_id() == inner.invocation_id
            assert inner.parent_invocation_id == outer.invocation_id
        assert current_invocation_id() == outer.invocation_id

    completions = sink.events("invocation_complete")
    assert [c["role"] for c in completions] == ["task_manager", "orchestrator"]


def test_tool_loop_records_ordered_calls_with_rounds_and_sequence():
    from langchain_core.tools import tool

    from tool_loop import run_tool_loop

    sink = RecordingSink()
    meter = _Meter()
    telemetry = _telemetry(sink, meter)

    @tool
    def echo(text: str) -> str:
        """Echo text."""
        return text

    @tool
    def boom() -> str:
        """Always fails."""
        raise RuntimeError("kaboom")

    class _Model:
        model_name = "fake"

        def __init__(self) -> None:
            self._responses = [
                AIMessage(
                    content="",
                    tool_calls=[
                        {"name": "echo", "args": {"text": "a"}, "id": "1"},
                        {"name": "missing", "args": {}, "id": "2"},
                    ],
                ),
                AIMessage(
                    content="",
                    tool_calls=[{"name": "boom", "args": {}, "id": "3"}],
                ),
                AIMessage(content="done"),
            ]

        def invoke(self, messages, **kwargs):
            return self._responses.pop(0)

    with telemetry.invocation(role="worker", agent="worker_agent"):
        response = run_tool_loop(
            _Model(),
            [("human", "go")],
            tools=[echo, boom],
            max_rounds=5,
        )

    assert response.content == "done"
    calls = sink.events("tool_call")
    assert [c["tool"] for c in calls] == ["echo", "missing", "boom"]
    assert [c["round_index"] for c in calls] == [0, 0, 1]
    assert [c["call_index"] for c in calls] == [0, 1, 0]
    assert [c["sequence"] for c in calls] == [0, 1, 2]
    assert [c["status"] for c in calls] == ["ok", "error", "error"]
    assert calls[1]["error_type"] == "unknown_tool"
    assert calls[2]["error_type"] == "tool_error"
    assert len({c["invocation_id"] for c in calls}) == 1
    assert all(c["duration_ms"] is not None for c in calls)

    invocation = sink.events("invocation_complete")[0]
    assert invocation["tool_calls"] == 3
    assert invocation["status"] == "ok"
    tool_attrs = meter.instruments["tool.call.count"].adds
    assert {attrs["tool.name"] for _, attrs in tool_attrs} == {
        "echo",
        "missing",
        "boom",
    }


def test_tool_loop_budget_exceeded_records_metric_and_error_status():
    from langchain_core.tools import tool

    from tool_loop import ToolLoopBudgetExceeded, run_tool_loop

    sink = RecordingSink()
    meter = _Meter()
    telemetry = _telemetry(sink, meter)

    @tool
    def noop() -> str:
        """Do nothing."""
        return "ok"

    class _Model:
        model_name = "fake"

        def invoke(self, messages, **kwargs):
            return AIMessage(
                content="",
                tool_calls=[{"name": "noop", "args": {}, "id": "1"}],
            )

    with pytest.raises(ToolLoopBudgetExceeded):
        with telemetry.invocation(role="worker", agent="worker_agent"):
            run_tool_loop(_Model(), [], tools=[noop], max_rounds=2)

    completion = sink.events("invocation_complete")[0]
    assert completion["status"] == "error"
    assert completion["error_type"] == "budget_exceeded"
    assert meter.instruments["tool.loop.budget_exceeded"].adds[0][1]["role"] == "worker"


def test_role_loop_wraps_entire_loop_in_one_invocation():
    from role_loop import run_role_loop

    sink = RecordingSink()
    telemetry = RecordingTelemetry(sink, enabled=True)

    class _Model:
        model_name = "fake"

        def invoke(self, messages, **kwargs):
            return AIMessage(
                content="done",
                usage_metadata={
                    "input_tokens": 10,
                    "output_tokens": 5,
                    "total_tokens": 15,
                },
            )

    reply = run_role_loop(
        _Model(),
        role="reviewer",
        system_prompt="sys",
        user_prompt="usr",
        tools=[],
        telemetry=telemetry,
        agent="review_agent",
        stream="review_agent",
        project="agentic",
        entrypoint="review_agent",
        pipeline="review_agent",
        stage="review",
    )

    assert reply == "done"
    completions = sink.events("invocation_complete")
    assert len(completions) == 1
    completion = completions[0]
    assert completion["role"] == "reviewer"
    assert completion["agent"] == "review_agent"
    assert completion["pipeline"] == "review_agent"
    assert completion["stage"] == "review"
    assert completion["llm_requests"] == 1
    assert completion["total_tokens"] == 15
    llm_requests = sink.events("llm_request")
    assert len(llm_requests) == 1
    assert llm_requests[0]["invocation_id"] == completion["invocation_id"]
    assert llm_requests[0]["role"] == "reviewer"


def test_loki_sink_indexes_bounded_role_label(monkeypatch):
    captured: Dict[str, Any] = {}

    class FakeResponse:
        status = 204

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(request, timeout=None):
        captured["body"] = request.data.decode("utf-8")
        return FakeResponse()

    import json

    import logger.sinks as sinks_module

    monkeypatch.setattr(sinks_module, "urlopen", fake_urlopen)
    sink = LokiSink("http://loki.test:3100")
    sink._available = True
    sink.emit(
        {
            "event": "invocation_complete",
            "agent": "worker_agent",
            "role": "worker",
            "invocation_id": "inv_abc",
            "component": "worker_agent",
        }
    )
    body = json.loads(captured["body"])
    stream = body["streams"][0]["stream"]
    assert stream["role"] == "worker"
    line = json.loads(body["streams"][0]["values"][0][1])
    assert "role" not in line
    assert line["invocation_id"] == "inv_abc"
