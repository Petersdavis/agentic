"""Tests for conditional routing: named predicates and expression strings."""

from __future__ import annotations

import pytest

from dag_schema.conditions import (
    ConditionError,
    PredicateRegistry,
    classify_condition,
    compile_expression,
    default_predicate_registry,
    evaluate_condition,
    evaluate_expression,
    validate_condition,
)


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------
def test_classify_named_predicate():
    kind = classify_condition("review_approved")
    assert kind.kind == "predicate"
    assert kind.value == "review_approved"


@pytest.mark.parametrize(
    "condition",
    [
        "review_status == 'APPROVED'",
        "current_task_id != '' and review_status not in ('COMPLETED', 'STALLED')",
        "not groomer_approved",
        "true",
        "false",
        "state.get('attempt_count', 0) >= 3",
    ],
)
def test_classify_expression(condition):
    assert classify_condition(condition).kind == "expression"


def test_classify_rejects_empty():
    with pytest.raises(ConditionError):
        classify_condition("   ")
    with pytest.raises(ConditionError):
        classify_condition(None)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Named predicates
# ---------------------------------------------------------------------------
def test_predicate_registry_register_and_evaluate():
    registry = PredicateRegistry()
    registry.register("always_yes", lambda state: "yes")
    assert registry.has("always_yes")
    assert registry.evaluate("always_yes", {}) == "yes"
    assert registry.names() == ("always_yes",)


def test_predicate_registry_rejects_bad_names():
    registry = PredicateRegistry()
    with pytest.raises(ConditionError):
        registry.register("not an identifier", lambda s: "x")
    with pytest.raises(ConditionError):
        registry.register("true", lambda s: "x")


def test_predicate_registry_unknown_predicate():
    registry = PredicateRegistry()
    with pytest.raises(ConditionError):
        registry.evaluate("missing", {})


def test_predicate_must_return_string():
    registry = PredicateRegistry({"bad": lambda s: 1})
    with pytest.raises(ConditionError):
        registry.evaluate("bad", {})


def test_default_registry_mirrors_orchestrator_routing():
    registry = default_predicate_registry()
    assert set(registry.names()) == {
        "review_approved",
        "review_rejected",
        "review_blocked",
        "review_outcome",
        "has_current_task",
        "plan_exhausted",
        "groomer_approved",
    }

    # should_continue_reviewer()
    assert registry.evaluate("review_approved", {"review_status": "APPROVED"}) == "approved"
    assert registry.evaluate("review_approved", {"review_status": "REJECTED"}) == "not_approved"
    assert registry.evaluate("review_rejected", {"review_status": "REJECTED"}) == "rejected"
    assert registry.evaluate("review_blocked", {"review_status": "BLOCKED"}) == "blocked"

    # review_outcome mirrors should_continue_reviewer() exactly
    assert registry.evaluate("review_outcome", {"review_status": "APPROVED"}) == "approved"
    assert registry.evaluate("review_outcome", {"review_status": "REJECTED"}) == "rejected"
    assert registry.evaluate("review_outcome", {"review_status": "BLOCKED"}) == "blocked"
    assert registry.evaluate("review_outcome", {}) == "blocked"

    # should_continue_planner()
    assert registry.evaluate("plan_exhausted", {"current_task_id": "t1", "review_status": "PENDING"}) == "has_task"
    assert registry.evaluate("plan_exhausted", {"current_task_id": "", "review_status": "COMPLETED"}) == "exhausted"
    assert registry.evaluate("plan_exhausted", {"current_task_id": "t1", "review_status": "STALLED"}) == "exhausted"

    # should_continue_groomer_review()
    assert registry.evaluate("groomer_approved", {"groomer_approved": True}) == "approved"
    assert registry.evaluate("groomer_approved", {}) == "rejected"


# ---------------------------------------------------------------------------
# Expression conditions
# ---------------------------------------------------------------------------
def test_expression_equality():
    assert evaluate_expression("review_status == 'APPROVED'", {"review_status": "APPROVED"}) == "true"
    assert evaluate_expression("review_status == 'APPROVED'", {"review_status": "REJECTED"}) == "false"


def test_expression_boolean_operators():
    state = {"current_task_id": "t1", "review_status": "PENDING"}
    expr = "current_task_id != '' and review_status not in ('COMPLETED', 'STALLED')"
    assert evaluate_expression(expr, state) == "true"
    assert evaluate_expression(expr, {"current_task_id": "", "review_status": "PENDING"}) == "false"


def test_expression_missing_state_key_is_none():
    assert evaluate_expression("review_status == 'APPROVED'", {}) == "false"
    assert evaluate_expression("review_status is none", {}) == "true"


def test_expression_state_get_with_default():
    assert evaluate_expression("state.get('attempt_count', 0) >= 3", {}) == "false"
    assert evaluate_expression("state.get('attempt_count', 0) >= 3", {"attempt_count": 3}) == "true"


def test_expression_literals():
    assert evaluate_expression("true", {}) == "true"
    assert evaluate_expression("false", {}) == "false"


@pytest.mark.parametrize(
    "bad",
    [
        "__import__('os').system('echo hi')",
        "open('/etc/passwd')",
        "review_status.upper() == 'X'",
        "lambda: 1",
        "[x for x in range(3)]",
        "review_status == 'APPROVED' or",
        "a.get(1, 2, 3)",
        "a.get(key=1, other=2)",
    ],
)
def test_expression_rejects_unsafe_or_invalid(bad):
    with pytest.raises(ConditionError):
        compile_expression(bad)


def test_expression_length_limit():
    long_expr = "x == " + "1" * 500
    with pytest.raises(ConditionError):
        compile_expression(long_expr)


# ---------------------------------------------------------------------------
# Unified evaluation
# ---------------------------------------------------------------------------
def test_evaluate_condition_dispatches_predicate_and_expression():
    registry = default_predicate_registry()
    assert evaluate_condition("review_approved", {"review_status": "APPROVED"}, registry) == "approved"
    assert evaluate_condition("review_status == 'APPROVED'", {"review_status": "APPROVED"}, registry) == "true"


def test_evaluate_condition_unknown_predicate():
    with pytest.raises(ConditionError):
        evaluate_condition("no_such_predicate", {}, default_predicate_registry())


def test_validate_condition_does_not_evaluate():
    registry = default_predicate_registry()
    assert validate_condition("review_approved", registry).kind == "predicate"
    assert validate_condition("review_status == 'X'", registry).kind == "expression"
    with pytest.raises(ConditionError):
        validate_condition("unknown_predicate", registry)
