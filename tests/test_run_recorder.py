"""Tests for the best-effort run recorder facade.

The facade's whole contract is that instrumentation can never fail or slow the
pipeline it observes, so every forced failure here asserts three things: the
sentinel result, exactly one warning carrying ``exc_info``, and a single call
into the store with no sleep in between. Success paths run against a real
``RunStore(SqliteStore(":memory:"))`` so the delegation is exercised end to end.
"""

from __future__ import annotations

import logging
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Callable

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from runtime.run_context import ENV_RUN_ID  # noqa: E402
from runtime.run_recorder import (  # noqa: E402
    LOGGER,
    safe_append_event,
    safe_create_run,
    safe_finish_run,
)
from storage.run_store import (  # noqa: E402
    RUN_STATUS_FAILED,
    RUN_STATUS_RUNNING,
    RUN_STATUS_SUCCEEDED,
    RunStore,
)
from storage.sqlite import SqliteStore  # noqa: E402

#: A syntactically valid run id, spelled out so assertions stay readable.
RUN_ID = "run_" + "a" * 32

#: A second valid run id, used wherever two runs must be told apart.
OTHER_RUN_ID = "run_" + "b" * 32

#: ``__name__`` of the module under test, spelled out for the log assertions.
LOGGER_NAME = "runtime.run_recorder"

#: A payload value that must never reach the log, on any path.
SECRET_PAYLOAD_TEXT = "SUPER-SECRET-PAYLOAD-CONTENT"

#: A valid ``stage`` payload; the facade passes it through unchanged.
STAGE_PAYLOAD: dict[str, Any] = {
    "stage": "prompt",
    "status": "started",
    "detail": SECRET_PAYLOAD_TEXT,
}


class _FatalError(BaseException):
    """A ``BaseException`` that is deliberately not an ``Exception``."""


class _FakeStore:
    """Duck-typed ``RunStore`` stand-in that records every call it receives."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def create_run(self, *args: Any, **kwargs: Any) -> str:
        self.calls.append(("create_run", args, kwargs))
        return RUN_ID

    def close_run(self, *args: Any, **kwargs: Any) -> bool:
        self.calls.append(("close_run", args, kwargs))
        return True

    def append_event(self, *args: Any, **kwargs: Any) -> int:
        self.calls.append(("append_event", args, kwargs))
        return 1


def _raising(exc: BaseException) -> Callable[..., Any]:
    """Return a stub that records its own calls and raises ``exc`` every time."""

    def raiser(*args: Any, **kwargs: Any) -> Any:
        raiser.calls.append((args, kwargs))
        raise exc

    raiser.calls = []  # type: ignore[attr-defined]
    return raiser


@pytest.fixture(autouse=True)
def _no_run_context(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test with no ambient run context."""
    monkeypatch.delenv(ENV_RUN_ID, raising=False)


@pytest.fixture
def sleep_calls(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Fail the test if the recorder sleeps; collect any sleep durations."""
    calls: list[float] = []

    def _sleep(seconds: float) -> None:
        calls.append(seconds)
        raise AssertionError("recorder must not sleep or block")

    monkeypatch.setattr(time, "sleep", _sleep)
    return calls


def _make_run_store() -> tuple[RunStore, SqliteStore]:
    sqlite_store = SqliteStore(":memory:")
    return RunStore(sqlite_store), sqlite_store


def _lock_database(
    monkeypatch: pytest.MonkeyPatch, sqlite_store: SqliteStore
) -> list[int]:
    """Make every write transaction report a locked database; count the tries."""
    attempts: list[int] = []

    def _raise_locked() -> Any:
        attempts.append(1)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(sqlite_store, "transaction", _raise_locked)
    return attempts


# -- safe_create_run -----------------------------------------------------


def test_safe_create_run_returns_the_created_run_id() -> None:
    store, _ = _make_run_store()

    run_id = safe_create_run(store, role="worker", pipeline="worker_agent")

    assert isinstance(run_id, str)
    assert run_id.startswith("run_")
    row = store.get_run(run_id)
    assert row is not None
    assert row["status"] == RUN_STATUS_RUNNING
    assert row["pipeline"] == "worker_agent"


def test_safe_create_run_forwards_arguments_unchanged() -> None:
    store = _FakeStore()

    result = safe_create_run(store, role="worker", task="task-006", attempt=2)

    assert result == RUN_ID
    assert store.calls == [
        ("create_run", (), {"role": "worker", "task": "task-006", "attempt": 2})
    ]


def test_safe_create_run_swallows_runtime_error_with_one_warning(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    sleep_calls: list[float],
) -> None:
    store = _FakeStore()
    boom = _raising(RuntimeError("registry unavailable"))
    monkeypatch.setattr(store, "create_run", boom)

    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        result = safe_create_run(store, role="worker")

    assert result is None
    assert len(boom.calls) == 1
    assert sleep_calls == []
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].name == LOGGER_NAME
    assert warnings[0].exc_info is not None
    assert warnings[0].exc_info[0] is RuntimeError


def test_safe_create_run_swallows_locked_database_error(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    sleep_calls: list[float],
) -> None:
    store, sqlite_store = _make_run_store()
    attempts = _lock_database(monkeypatch, sqlite_store)

    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        result = safe_create_run(store, role="worker")

    assert result is None
    assert attempts == [1]
    assert sleep_calls == []
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].exc_info is not None
    assert warnings[0].exc_info[0] is sqlite3.OperationalError
    assert "database is locked" in str(warnings[0].exc_info[1])


# -- safe_finish_run ------------------------------------------------------


def test_safe_finish_run_closes_the_run_and_returns_true() -> None:
    store, _ = _make_run_store()
    run_id = safe_create_run(store, role="worker")
    assert run_id is not None

    assert safe_finish_run(store, run_id, RUN_STATUS_SUCCEEDED) is True

    row = store.get_run(run_id)
    assert row is not None
    assert row["status"] == RUN_STATUS_SUCCEEDED
    assert row["ended_at"] is not None


def test_safe_finish_run_forwards_the_error_argument() -> None:
    store = _FakeStore()

    assert safe_finish_run(store, RUN_ID, RUN_STATUS_FAILED, "boom") is True

    assert store.calls == [
        ("close_run", (RUN_ID, RUN_STATUS_FAILED), {"error": "boom"})
    ]


def test_safe_finish_run_returns_false_on_second_close_without_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A ``False`` from ``close_run`` is a normal outcome, not a logged error."""
    store, _ = _make_run_store()
    run_id = safe_create_run(store, role="worker")
    assert run_id is not None
    assert safe_finish_run(store, run_id, RUN_STATUS_SUCCEEDED) is True

    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        assert safe_finish_run(store, run_id, RUN_STATUS_FAILED) is False

    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


def test_safe_finish_run_swallows_runtime_error_with_one_warning(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    sleep_calls: list[float],
) -> None:
    store = _FakeStore()
    boom = _raising(RuntimeError("registry unavailable"))
    monkeypatch.setattr(store, "close_run", boom)

    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        result = safe_finish_run(store, RUN_ID, RUN_STATUS_SUCCEEDED)

    assert result is False
    assert len(boom.calls) == 1
    assert sleep_calls == []
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].exc_info is not None
    assert warnings[0].exc_info[0] is RuntimeError


def test_safe_finish_run_swallows_locked_database_error(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    sleep_calls: list[float],
) -> None:
    store, sqlite_store = _make_run_store()
    run_id = safe_create_run(store, role="worker")
    assert run_id is not None
    attempts = _lock_database(monkeypatch, sqlite_store)

    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        result = safe_finish_run(store, run_id, RUN_STATUS_FAILED, "boom")

    assert result is False
    assert attempts == [1]
    assert sleep_calls == []
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].exc_info is not None
    assert warnings[0].exc_info[0] is sqlite3.OperationalError
    row = store.get_run(run_id)
    assert row is not None
    assert row["status"] == RUN_STATUS_RUNNING


def test_safe_finish_run_swallows_a_rejected_terminal_status(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``close_run('running')`` raises ``ValueError``; the facade swallows it."""
    store, _ = _make_run_store()
    run_id = safe_create_run(store, role="worker")
    assert run_id is not None

    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        result = safe_finish_run(store, run_id, RUN_STATUS_RUNNING)

    assert result is False
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].exc_info is not None
    assert warnings[0].exc_info[0] is ValueError


# -- safe_append_event ---------------------------------------------------


def test_safe_append_event_writes_the_event_for_an_explicit_run_id() -> None:
    store, _ = _make_run_store()
    run_id = safe_create_run(store, role="worker")
    assert run_id is not None

    assert safe_append_event(store, "stage", STAGE_PAYLOAD, run_id=run_id) is True

    events = store.list_events(run_id)
    assert len(events) == 1
    assert events[0]["kind"] == "stage"


def test_safe_append_event_falls_back_to_the_current_run_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _ = _make_run_store()
    run_id = safe_create_run(store, role="worker")
    assert run_id is not None
    monkeypatch.setenv(ENV_RUN_ID, run_id)

    assert safe_append_event(store, "stage", STAGE_PAYLOAD) is True

    assert len(store.list_events(run_id)) == 1


def test_safe_append_event_prefers_an_explicit_run_id_over_the_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _ = _make_run_store()
    context_run_id = safe_create_run(store, role="worker", run_id=OTHER_RUN_ID)
    explicit_run_id = safe_create_run(store, role="worker", run_id=RUN_ID)
    assert context_run_id == OTHER_RUN_ID
    assert explicit_run_id == RUN_ID
    monkeypatch.setenv(ENV_RUN_ID, OTHER_RUN_ID)

    assert safe_append_event(store, "stage", STAGE_PAYLOAD, run_id=RUN_ID) is True

    assert len(store.list_events(RUN_ID)) == 1
    assert store.list_events(OTHER_RUN_ID) == []


def test_safe_append_event_composes_its_arguments_for_run_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The facade takes ``(kind, payload)`` first but delegates by keyword."""
    store = _FakeStore()
    monkeypatch.setenv(ENV_RUN_ID, RUN_ID)

    assert safe_append_event(store, "stage", STAGE_PAYLOAD) is True

    expected = {
        "run_id": RUN_ID,
        "kind": "stage",
        "payload": STAGE_PAYLOAD,
    }
    assert store.calls == [("append_event", (), expected)]


def test_safe_append_event_drops_the_event_without_a_run_context(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = _FakeStore()

    with caplog.at_level(logging.DEBUG, logger=LOGGER_NAME):
        result = safe_append_event(store, "stage", STAGE_PAYLOAD)

    assert result is False
    assert store.calls == []
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
    debugs = [r for r in caplog.records if r.levelno == logging.DEBUG]
    assert len(debugs) == 1
    assert debugs[0].name == LOGGER_NAME
    assert SECRET_PAYLOAD_TEXT not in caplog.text


def test_safe_append_event_swallows_runtime_error_with_one_warning(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    sleep_calls: list[float],
) -> None:
    store = _FakeStore()
    boom = _raising(RuntimeError("registry unavailable"))
    monkeypatch.setattr(store, "append_event", boom)

    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        result = safe_append_event(store, "stage", STAGE_PAYLOAD, run_id=RUN_ID)

    assert result is False
    assert len(boom.calls) == 1
    assert sleep_calls == []
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].exc_info is not None
    assert warnings[0].exc_info[0] is RuntimeError
    assert SECRET_PAYLOAD_TEXT not in caplog.text


def test_safe_append_event_swallows_locked_database_error(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    sleep_calls: list[float],
) -> None:
    store, sqlite_store = _make_run_store()
    run_id = safe_create_run(store, role="worker")
    assert run_id is not None
    attempts = _lock_database(monkeypatch, sqlite_store)

    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        result = safe_append_event(store, "stage", STAGE_PAYLOAD, run_id=run_id)

    assert result is False
    assert attempts == [1]
    assert sleep_calls == []
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].exc_info is not None
    assert warnings[0].exc_info[0] is sqlite3.OperationalError
    assert SECRET_PAYLOAD_TEXT not in caplog.text


def test_safe_append_event_swallows_an_unknown_event_kind(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``RunStore`` raises ``ValueError`` for an unknown kind (ADR 0001)."""
    store, _ = _make_run_store()
    run_id = safe_create_run(store, role="worker")
    assert run_id is not None

    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        result = safe_append_event(store, "not_a_kind", {"x": 1}, run_id=run_id)

    assert result is False
    assert store.list_events(run_id) == []
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].exc_info is not None
    assert warnings[0].exc_info[0] is ValueError


def test_safe_append_event_hands_the_payload_to_run_store_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The facade neither validates, truncates, nor rebuilds the payload."""
    fake = _FakeStore()
    payload = dict(STAGE_PAYLOAD)
    monkeypatch.setenv(ENV_RUN_ID, RUN_ID)

    safe_append_event(fake, "stage", payload)

    assert len(fake.calls) == 1
    recorded = fake.calls[0][2]["payload"]
    assert recorded is payload


def test_safe_append_event_leaves_the_per_kind_caps_to_run_store() -> None:
    """An over-cap field is still truncated by ``RunStore`` on the way through."""
    store, _ = _make_run_store()
    run_id = safe_create_run(store, role="worker")
    assert run_id is not None

    oversized = {"stage": "prompt", "status": "started", "detail": "x" * 5000}
    assert safe_append_event(store, "stage", oversized, run_id=run_id) is True

    events = store.list_events(run_id)
    assert len(events) == 1
    assert "truncated 4000 chars" in events[0]["payload_json"]


# -- exception boundaries ------------------------------------------------


@pytest.mark.parametrize(
    ("method_name", "invoke"),
    [
        ("create_run", lambda store: safe_create_run(store, role="worker")),
        (
            "close_run",
            lambda store: safe_finish_run(store, RUN_ID, RUN_STATUS_SUCCEEDED),
        ),
        (
            "append_event",
            lambda store: safe_append_event(
                store, "stage", STAGE_PAYLOAD, run_id=RUN_ID
            ),
        ),
    ],
)
def test_recorder_never_catches_base_exceptions(
    monkeypatch: pytest.MonkeyPatch,
    method_name: str,
    invoke: Callable[[_FakeStore], Any],
) -> None:
    store = _FakeStore()
    monkeypatch.setattr(store, method_name, _raising(_FatalError("fatal")))

    with pytest.raises(_FatalError):
        invoke(store)


def test_recorder_module_logger_is_module_scoped() -> None:
    assert LOGGER.name == LOGGER_NAME
    assert LOGGER is logging.getLogger(LOGGER_NAME)
