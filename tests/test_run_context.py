"""Tests for the run id generator and run-context environment helpers."""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from runtime.run_context import (  # noqa: E402
    ENV_PARENT_RUN_ID,
    ENV_RUN_ID,
    RUN_ID_PATTERN,
    build_child_env,
    get_current_run_id,
    new_run_id,
)

#: A syntactically valid run id, spelled out so assertions stay readable.
RUN_ID = "run_" + "a" * 32

#: Another valid run id, used where two distinct ids must be told apart.
OTHER_RUN_ID = "run_" + "b" * 32

#: A W3C trace parent in the shape ``src/logger/tracer.py`` produces.
TRACEPARENT = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"


def test_new_run_id_matches_run_id_pattern() -> None:
    run_id = new_run_id()

    assert RUN_ID_PATTERN.match(run_id) is not None
    assert re.fullmatch(r"run_[0-9a-f]{32}", run_id) is not None
    assert run_id.startswith("run_")
    assert len(run_id) == len("run_") + 32
    assert run_id == run_id.lower()
    assert "-" not in run_id


def test_new_run_id_is_unique_across_repeated_calls() -> None:
    ids = [new_run_id() for _ in range(200)]

    assert len(set(ids)) == len(ids)
    assert all(RUN_ID_PATTERN.match(run_id) for run_id in ids)


def test_run_id_pattern_accepts_and_rejects_values() -> None:
    assert RUN_ID_PATTERN.match(RUN_ID) is not None
    assert RUN_ID_PATTERN.match("run_" + "0123456789abcdef" * 2) is not None

    rejected = [
        "",
        "run_",
        "run_" + "a" * 31,
        "run_" + "a" * 33,
        "run_" + "A" * 32,
        "run_" + "g" * 32,
        "run-" + "a" * 32,
        "xun_" + "a" * 32,
        "a" * 32,
        "run_" + "a" * 16 + "-" + "a" * 15,
        "run_" + "a" * 32 + " ",
    ]
    for value in rejected:
        assert RUN_ID_PATTERN.match(value) is None, value


def test_environment_variable_names_match_the_contract() -> None:
    assert ENV_RUN_ID == "AGENTIC_RUN_ID"
    assert ENV_PARENT_RUN_ID == "AGENTIC_PARENT_RUN_ID"


def test_get_current_run_id_returns_none_without_run_context() -> None:
    assert get_current_run_id({}) is None
    assert get_current_run_id({ENV_RUN_ID: ""}) is None
    # A parent id alone never creates run context.
    assert get_current_run_id({ENV_PARENT_RUN_ID: OTHER_RUN_ID}) is None


def test_get_current_run_id_rejects_a_malformed_run_id() -> None:
    assert get_current_run_id({ENV_RUN_ID: "run_nothex"}) is None
    assert get_current_run_id({ENV_RUN_ID: RUN_ID + "\n"}) is None


def test_get_current_run_id_returns_the_configured_run_id() -> None:
    assert get_current_run_id({ENV_RUN_ID: RUN_ID}) == RUN_ID
    assert (
        get_current_run_id({ENV_RUN_ID: RUN_ID, ENV_PARENT_RUN_ID: OTHER_RUN_ID})
        == RUN_ID
    )


def test_get_current_run_id_defaults_to_os_environ(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(ENV_RUN_ID, raising=False)
    assert get_current_run_id() is None

    monkeypatch.setenv(ENV_RUN_ID, "")
    assert get_current_run_id() is None

    monkeypatch.setenv(ENV_RUN_ID, RUN_ID)
    assert get_current_run_id() == RUN_ID


def test_get_current_run_id_never_mints_an_id_in_a_child() -> None:
    # Absent context stays absent: a child must not invent an id for itself.
    assert get_current_run_id({}) is None
    assert get_current_run_id({ENV_RUN_ID: ""}) is None


def test_build_child_env_injects_run_id_without_a_parent() -> None:
    env = build_child_env(run_id=RUN_ID, base_env={"PATH": "/usr/bin"})

    assert env[ENV_RUN_ID] == RUN_ID
    assert ENV_PARENT_RUN_ID not in env
    assert env["PATH"] == "/usr/bin"


def test_build_child_env_uses_the_current_run_id_as_parent() -> None:
    base_env = {ENV_RUN_ID: OTHER_RUN_ID, "HOME": "/home/tester"}

    env = build_child_env(run_id=RUN_ID, base_env=base_env)

    assert env[ENV_RUN_ID] == RUN_ID
    assert env[ENV_PARENT_RUN_ID] == OTHER_RUN_ID
    assert env["HOME"] == "/home/tester"


def test_build_child_env_sets_an_explicit_parent_run_id() -> None:
    base_env = {ENV_RUN_ID: OTHER_RUN_ID, ENV_PARENT_RUN_ID: "run_" + "c" * 32}

    env = build_child_env(run_id=RUN_ID, parent_run_id=RUN_ID, base_env=base_env)

    assert env[ENV_PARENT_RUN_ID] == RUN_ID


def test_build_child_env_removes_an_inherited_parent_run_id_without_context() -> None:
    base_env = {ENV_PARENT_RUN_ID: OTHER_RUN_ID, "PATH": "/usr/bin"}

    env = build_child_env(run_id=RUN_ID, base_env=base_env)

    assert ENV_PARENT_RUN_ID not in env
    assert env[ENV_RUN_ID] == RUN_ID
    assert env["PATH"] == "/usr/bin"


def test_build_child_env_preserves_traceparent_and_unrelated_variables() -> None:
    base_env = {
        "TRACEPARENT": TRACEPARENT,
        "TRACESTATE": "vendor=value",
        "PATH": "/usr/bin:/bin",
        ENV_RUN_ID: OTHER_RUN_ID,
        "EMPTY": "",
    }

    env = build_child_env(run_id=RUN_ID, base_env=base_env)

    assert env["TRACEPARENT"] == TRACEPARENT
    assert env["TRACESTATE"] == "vendor=value"
    assert env["PATH"] == "/usr/bin:/bin"
    assert env["EMPTY"] == ""
    # Keys inherited from the base mapping keep their order; the injected key is
    # appended rather than rewriting or reordering anything.
    assert list(env) == [
        "TRACEPARENT",
        "TRACESTATE",
        "PATH",
        ENV_RUN_ID,
        "EMPTY",
        ENV_PARENT_RUN_ID,
    ]


def test_build_child_env_does_not_mutate_base_env() -> None:
    base_env = {"TRACEPARENT": TRACEPARENT, ENV_RUN_ID: OTHER_RUN_ID}
    snapshot = dict(base_env)

    env = build_child_env(run_id=RUN_ID, base_env=base_env)

    assert base_env == snapshot
    assert env is not base_env


def test_build_child_env_does_not_mutate_os_environ(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_RUN_ID, OTHER_RUN_ID)
    monkeypatch.delenv(ENV_PARENT_RUN_ID, raising=False)
    monkeypatch.setenv("TRACEPARENT", TRACEPARENT)
    snapshot = dict(os.environ)

    env = build_child_env(run_id=RUN_ID)

    assert env[ENV_RUN_ID] == RUN_ID
    assert env[ENV_PARENT_RUN_ID] == OTHER_RUN_ID
    assert env["TRACEPARENT"] == TRACEPARENT
    assert dict(os.environ) == snapshot


def test_build_child_env_rejects_an_empty_run_id() -> None:
    with pytest.raises(ValueError):
        build_child_env(run_id="", base_env={})


def test_child_env_round_trips_into_the_childs_run_context() -> None:
    parent_env = {ENV_RUN_ID: OTHER_RUN_ID}

    child_env = build_child_env(run_id=RUN_ID, base_env=parent_env)

    assert get_current_run_id(child_env) == RUN_ID
    assert child_env[ENV_PARENT_RUN_ID] == OTHER_RUN_ID


def test_package_reexports_the_public_names() -> None:
    import runtime

    assert runtime.new_run_id is new_run_id
    assert runtime.RUN_ID_PATTERN is RUN_ID_PATTERN
    assert runtime.ENV_RUN_ID == ENV_RUN_ID
    assert runtime.ENV_PARENT_RUN_ID == ENV_PARENT_RUN_ID
    assert runtime.get_current_run_id is get_current_run_id
    assert runtime.build_child_env is build_child_env
