"""Tests for the small, explicit routing API (``dag_schema.routing``).

These tests exercise the routing verbs in isolation — no LangGraph, no
compiler — so predicate evaluation is deterministic and independently
verifiable:

* ``route`` evaluates a condition to a raw route key;
* ``resolve_route`` maps that key to a target node id / ``END``;
* ``RoutingRule`` / ``RoutingTable`` are the data form of the YAML
  ``conditionals:`` block;
* ``build_routing_table`` mirrors the canonical pipeline DAG;
* the legacy ``should_continue_*`` shims in ``graph.py`` agree with the
  declarative rules (parity).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from dag_schema import END, default_predicate_registry, load_dag
from dag_schema.routing import (
    ROUTING_VERBS,
    RoutingError,
    RoutingRule,
    RoutingTable,
    build_routing_table,
    resolve_route,
    route,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
PIPELINE = REPO_ROOT / "pipelines" / "orchestrator.yaml"


# ---------------------------------------------------------------------------
# Verbs
# ---------------------------------------------------------------------------
def test_routing_verbs_are_explicit():
    assert ROUTING_VERBS == ("route", "resolve_route")


def test_route_named_predicate():
    registry = default_predicate_registry()
    assert route("review_outcome", {"review_status": "APPROVED"}, registry) == "approved"
    assert route("review_outcome", {"review_status": "REJECTED"}, registry) == "rejected"
    assert route("review_outcome", {"review_status": "BLOCKED"}, registry) == "blocked"


def test_route_expression():
    registry = default_predicate_registry()
    assert route("review_status == 'APPROVED'", {"review_status": "APPROVED"}, registry) == "true"
    assert route("review_status == 'APPROVED'", {"review_status": "REJECTED"}, registry) == "false"


def test_route_is_deterministic():
    registry = default_predicate_registry()
    state = {"current_task_id": "t1", "review_status": "PENDING"}
    results = {route("plan_exhausted", state, registry) for _ in range(20)}
    assert results == {"has_task"}


def test_route_does_not_mutate_state():
    registry = default_predicate_registry()
    state = {"current_task_id": "t1", "review_status": "PENDING"}
    snapshot = dict(state)
    route("plan_exhausted", state, registry)
    assert state == snapshot


# ---------------------------------------------------------------------------
# RoutingRule
# ---------------------------------------------------------------------------
def test_routing_rule_normalizes_route_keys():
    rule = RoutingRule(
        source="reviewer",
        condition="review_outcome",
        routes={"APPROVED": "planner", "Rejected": "code_writer"},
    )
    assert rule.routes == {"approved": "planner", "rejected": "code_writer"}


def test_routing_rule_requires_source_and_condition():
    with pytest.raises(RoutingError):
        RoutingRule(source="", condition="x")
    with pytest.raises(RoutingError):
        RoutingRule(source="reviewer", condition="   ")


def test_routing_rule_route_and_resolve():
    registry = default_predicate_registry()
    rule = RoutingRule(
        source="reviewer",
        condition="review_outcome",
        routes={"approved": "planner", "rejected": "code_writer", "blocked": END},
    )
    assert rule.route({"review_status": "APPROVED"}, registry) == "approved"
    assert rule.resolve({"review_status": "APPROVED"}, registry) == "planner"
    assert rule.resolve({"review_status": "REJECTED"}, registry) == "code_writer"
    assert rule.resolve({"review_status": "BLOCKED"}, registry) == END


def test_routing_rule_default_fallback():
    registry = default_predicate_registry()
    rule = RoutingRule(
        source="reviewer",
        condition="review_outcome",
        routes={"approved": "planner"},
        default="code_writer",
    )
    # "rejected" is not in routes -> default
    assert rule.resolve({"review_status": "REJECTED"}, registry) == "code_writer"


def test_routing_rule_unmatched_without_default_ends():
    registry = default_predicate_registry()
    rule = RoutingRule(
        source="reviewer",
        condition="review_outcome",
        routes={"approved": "planner"},
    )
    assert rule.resolve({"review_status": "REJECTED"}, registry) == END


def test_routing_rule_to_transition_roundtrip():
    rule = RoutingRule(
        source="planner",
        condition="plan_exhausted",
        routes={"exhausted": END, "has_task": "code_writer"},
        default=END,
    )
    transition = rule.to_transition()
    assert transition.source == "planner"
    assert transition.condition == "plan_exhausted"
    assert transition.routes == {"exhausted": END, "has_task": "code_writer"}
    assert transition.default == END


# ---------------------------------------------------------------------------
# RoutingTable
# ---------------------------------------------------------------------------
def test_routing_table_add_get_and_sources():
    table = RoutingTable()
    table.add(RoutingRule(source="a", condition="review_approved", routes={"approved": "b"}))
    table.add(RoutingRule(source="c", condition="review_rejected", routes={"rejected": "d"}))
    assert table.has("a")
    assert not table.has("z")
    assert table.sources() == ("a", "c")
    assert table.get("a").condition == "review_approved"


def test_routing_table_get_unknown_source():
    table = RoutingTable()
    with pytest.raises(RoutingError):
        table.get("missing")


def test_routing_table_add_rejects_non_rule():
    table = RoutingTable()
    with pytest.raises(RoutingError):
        table.add("not a rule")  # type: ignore[arg-type]


def test_routing_table_resolve():
    registry = default_predicate_registry()
    table = RoutingTable()
    table.add(
        RoutingRule(
            source="human_review",
            condition="groomer_approved",
            routes={"approved": "planner", "rejected": "groomer"},
        )
    )
    assert table.resolve("human_review", {"groomer_approved": True}, registry) == "planner"
    assert table.resolve("human_review", {}, registry) == "groomer"


def test_routing_table_to_transitions():
    table = RoutingTable()
    table.add(RoutingRule(source="a", condition="review_approved", routes={"approved": "b"}))
    transitions = table.to_transitions()
    assert len(transitions) == 1
    assert transitions[0].source == "a"


# ---------------------------------------------------------------------------
# build_routing_table from the canonical pipeline
# ---------------------------------------------------------------------------
def test_build_routing_table_from_pipeline():
    dag = load_dag(PIPELINE, registry=default_predicate_registry(), allow_cycles=True)
    table = build_routing_table(dag)
    assert set(table.sources()) == {"human_review", "planner", "reviewer"}

    registry = default_predicate_registry()
    # human_review -> groomer_approved
    assert table.resolve("human_review", {"groomer_approved": True}, registry) == "planner"
    assert table.resolve("human_review", {"groomer_approved": False}, registry) == "groomer"
    # planner -> plan_exhausted
    assert table.resolve("planner", {"current_task_id": "t1"}, registry) == "code_writer"
    assert table.resolve("planner", {"current_task_id": ""}, registry) == END
    # reviewer -> review_outcome
    assert table.resolve("reviewer", {"review_status": "APPROVED"}, registry) == "planner"
    assert table.resolve("reviewer", {"review_status": "REJECTED"}, registry) == "code_writer"
    assert table.resolve("reviewer", {"review_status": "BLOCKED"}, registry) == END


# ---------------------------------------------------------------------------
# The legacy should_continue_* shims are gone
# ---------------------------------------------------------------------------
def test_legacy_routing_shims_are_removed():
    """Routing lives only in the declarative table; graph.py keeps no shims."""
    import graph

    for name in (
        "should_continue_reviewer",
        "should_continue_planner",
        "should_continue_groomer_review",
    ):
        assert not hasattr(graph, name), f"legacy routing shim {name} still exists"


def test_declarative_rules_cover_the_legacy_routing_behaviour():
    """The declarative table reproduces the old should_continue_* decisions."""
    dag = load_dag(PIPELINE, registry=default_predicate_registry(), allow_cycles=True)
    table = build_routing_table(dag)
    registry = default_predicate_registry()

    reviewer_states = [
        ({"current_task_id": "t1", "review_status": "APPROVED"}, "planner"),
        ({"current_task_id": "t1", "review_status": "REJECTED"}, "code_writer"),
        ({"current_task_id": "t1", "review_status": "BLOCKED"}, END),
        ({"current_task_id": "t1", "review_status": ""}, END),
    ]
    for state, expected in reviewer_states:
        assert table.resolve("reviewer", state, registry) == expected

    planner_states = [
        ({"current_task_id": "t1", "review_status": "PENDING"}, "code_writer"),
        ({"current_task_id": "", "review_status": "COMPLETED"}, END),
        ({"current_task_id": "t1", "review_status": "STALLED"}, END),
    ]
    for state, expected in planner_states:
        assert table.resolve("planner", state, registry) == expected

    groomer_states = [
        ({"groomer_approved": True}, "planner"),
        ({"groomer_approved": False}, "groomer"),
        ({}, "groomer"),
    ]
    for state, expected in groomer_states:
        assert table.resolve("human_review", state, registry) == expected
