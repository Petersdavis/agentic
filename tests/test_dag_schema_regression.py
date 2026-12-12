"""Behaviour regression tests for the migrated (YAML/compiler) runtime path.

Where ``test_dag_schema_parity.py`` pins the *wiring* (nodes/edges/routes), this
module pins the *behaviour*: a pipeline compiled from a declarative
:class:`~dag_schema.types.Dag` must produce the same state transitions the
legacy hand-wired graph produced.  Each test builds a small DAG, compiles it
with :func:`dag_schema.compile_dag`, injects fake services and asserts on the
resulting state.

These are regression tests: if a future change to the compiler, the execution
contract or a verb handler alters observable behaviour, one of these fails.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from dag_schema import (
    END,
    ContextInjection,
    NodeResult,
    build_default_contract,
    compile_dag,
    default_predicate_registry,
    load_dag,
)
from dag_schema.custom_nodes import orchestrator_custom_nodes
from dag_schema.types import (
    ConditionalTransition,
    Dag,
    Edge,
    GraphMetadata,
    Node,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
PIPELINE = REPO_ROOT / "pipelines" / "orchestrator.yaml"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _review_dag(max_attempts: int = 3) -> Dag:
    """reviewer -> (approved: done | rejected/blocked: END)."""
    return Dag(
        schema_version=1,
        graph=GraphMetadata(id="review-flow", checkpointer="none"),
        entrypoint="reviewer",
        nodes=(
            Node(id="reviewer", verb="review", args={"max_attempts": max_attempts}),
            Node(id="done", verb="route"),
        ),
        conditionals=(
            ConditionalTransition(
                source="reviewer",
                condition="review_outcome",
                routes={"approved": "done", "rejected": END, "blocked": END},
                default=END,
            ),
        ),
        terminal_states=(END,),
    )


# ---------------------------------------------------------------------------
# Review gate behaviour (the core merge/reject decision)
# ---------------------------------------------------------------------------
def test_review_approves_clean_diff():
    compiled = compile_dag(_review_dag())
    result = compiled.graph.invoke(
        {"diff": "diff --git a/x b/x", "validation_output": "All tests passed.", "attempt_count": 1}
    )
    assert result["review_status"] == "APPROVED"
    assert result["feedback"] == ""


def test_review_rejects_empty_diff():
    compiled = compile_dag(_review_dag())
    result = compiled.graph.invoke({"diff": "", "validation_output": "", "attempt_count": 1})
    assert result["review_status"] == "REJECTED"
    assert "No git diff" in result["feedback"]


def test_review_rejects_failing_validation():
    compiled = compile_dag(_review_dag())
    result = compiled.graph.invoke(
        {"diff": "diff --git a/x b/x", "validation_output": "Tests FAILED", "attempt_count": 1}
    )
    assert result["review_status"] == "REJECTED"
    assert "FAILED" in result["feedback"]


def test_review_circuit_breaker_blocks_after_max_attempts():
    compiled = compile_dag(_review_dag(max_attempts=3))
    result = compiled.graph.invoke({"diff": "", "validation_output": "", "attempt_count": 3})
    assert result["review_status"] == "BLOCKED"
    assert "Circuit breaker tripped after 3 attempts" in result["feedback"]


def test_review_approved_routes_to_next_node():
    """An APPROVED review follows the ``approved`` route to the next node."""
    compiled = compile_dag(_review_dag())
    result = compiled.graph.invoke(
        {"diff": "diff", "validation_output": "ok", "attempt_count": 1}
    )
    # The ``done`` route node ran (its log line is present).
    assert any("[route:done]" in line for line in result["logs"])


def test_review_rejected_ends_graph():
    """A REJECTED review routes to END (no ``done`` node log)."""
    compiled = compile_dag(_review_dag())
    result = compiled.graph.invoke({"diff": "", "validation_output": "", "attempt_count": 1})
    assert not any("[route:done]" in line for line in result["logs"])


# ---------------------------------------------------------------------------
# Human review behaviour (auto-approve vs interrupt)
# ---------------------------------------------------------------------------
def _human_review_dag() -> Dag:
    return Dag(
        schema_version=1,
        graph=GraphMetadata(id="human", checkpointer="none"),
        entrypoint="human_review",
        nodes=(
            Node(
                id="human_review",
                verb="human_review",
                args={"report_state_key": "grooming_report", "approve_state_key": "groomer_approved"},
            ),
            Node(id="planner", verb="route"),
            Node(id="groomer", verb="route"),
        ),
        conditionals=(
            ConditionalTransition(
                source="human_review",
                condition="groomer_approved",
                routes={"approved": "planner", "rejected": "groomer"},
            ),
        ),
        terminal_states=(END,),
    )


def test_human_review_auto_approves_without_interrupt():
    """Non-interactive: no interrupt service -> auto-approve -> planner."""
    compiled = compile_dag(_human_review_dag())
    result = compiled.graph.invoke({"grooming_report": "proposal"})
    assert result["groomer_approved"] is True
    assert any("[route:planner]" in line for line in result["logs"])


def test_human_review_interrupt_rejection_routes_to_groomer():
    """An injected interrupt returning a rejection routes back to groomer."""
    compiled = compile_dag(
        _human_review_dag(),
        services={"interrupt": lambda payload: "please revise"},
    )
    result = compiled.graph.invoke({"grooming_report": "proposal"})
    assert result["groomer_approved"] is False
    assert result["groomer_feedback"] == "please revise"
    assert any("[route:groomer]" in line for line in result["logs"])


def test_human_review_interrupt_acceptance_routes_to_planner():
    compiled = compile_dag(
        _human_review_dag(),
        services={"interrupt": lambda payload: "accept"},
    )
    result = compiled.graph.invoke({"grooming_report": "proposal"})
    assert result["groomer_approved"] is True
    assert any("[route:planner]" in line for line in result["logs"])


# ---------------------------------------------------------------------------
# Generic verb behaviour: llm_prompt (memory curation) and memory_lookup
# ---------------------------------------------------------------------------
def test_llm_prompt_writes_output_state_key():
    """The ``llm_prompt`` verb (memory_agent replacement) writes its output key."""
    captured = {}

    def fake_llm(messages, role=None, args=None):
        captured["role"] = role
        captured["messages"] = messages
        return "[MEMORY] {\"category\": \"discovery\", \"summary\": \"x\"}"

    dag = Dag(
        schema_version=1,
        graph=GraphMetadata(id="llm", checkpointer="none"),
        entrypoint="memory_agent",
        nodes=(
            Node(
                id="memory_agent",
                verb="llm_prompt",
                # ``memory_context`` is part of AgentState so the update survives.
                args={"role": "memory", "output_state_key": "memory_context"},
                context=(ContextInjection(text="curate this", role="system_prompt"),),
            ),
        ),
        terminal_states=(END,),
    )
    compiled = compile_dag(dag, services={"llm": fake_llm})
    result = compiled.graph.invoke({"validation_output": "worker output"})
    assert result["memory_context"].startswith("[MEMORY]")
    assert captured["role"] == "memory"


def test_llm_prompt_degrades_without_llm_service():
    dag = Dag(
        schema_version=1,
        graph=GraphMetadata(id="llm-none", checkpointer="none"),
        entrypoint="memory_agent",
        nodes=(
            Node(
                id="memory_agent",
                verb="llm_prompt",
                args={"role": "memory", "output_state_key": "memory_context"},
            ),
        ),
        terminal_states=(END,),
    )
    compiled = compile_dag(dag)
    result = compiled.graph.invoke({})
    assert result["memory_context"] == ""
    assert any("no 'llm' service" in line for line in result["logs"])


def test_memory_lookup_injects_memory_context():
    class FakeMemory:
        def retrieve_for_task(self, task_spec, project="default", top_k=5, min_similarity=0.75):
            return [{"category": "discovery", "content": "remembered fact"}]

    dag = Dag(
        schema_version=1,
        graph=GraphMetadata(id="mem", checkpointer="none"),
        entrypoint="memory_lookup",
        nodes=(Node(id="memory_lookup", verb="memory_lookup"),),
        terminal_states=(END,),
    )
    compiled = compile_dag(dag, services={"memory": FakeMemory()})
    result = compiled.graph.invoke({"current_task": {"id": "t1"}})
    assert result["retrieved_memories"] == [{"category": "discovery", "content": "remembered fact"}]
    assert "remembered fact" in result["memory_context"]


# ---------------------------------------------------------------------------
# Full multi-node flow: routing across several nodes
# ---------------------------------------------------------------------------
def test_multi_node_flow_routes_through_conditional():
    """A start -> branch -> (a|b) flow routes by state and reaches the right node."""
    dag = Dag(
        schema_version=1,
        graph=GraphMetadata(id="flow", checkpointer="none"),
        entrypoint="start",
        nodes=(
            Node(id="start", verb="route"),
            Node(id="approved", verb="route"),
            Node(id="rejected", verb="route"),
        ),
        conditionals=(
            ConditionalTransition(
                source="start",
                condition="review_status == 'APPROVED'",
                routes={"true": "approved", "false": "rejected"},
                default=END,
            ),
        ),
        terminal_states=(END,),
    )
    compiled = compile_dag(dag)
    approved = compiled.graph.invoke({"review_status": "APPROVED"})
    assert any("[route:approved]" in line for line in approved["logs"])
    assert not any("[route:rejected]" in line for line in approved["logs"])

    rejected = compiled.graph.invoke({"review_status": "REJECTED"})
    assert any("[route:rejected]" in line for line in rejected["logs"])
    assert not any("[route:approved]" in line for line in rejected["logs"])


def test_logs_accumulate_across_nodes():
    """Each node appends to ``logs`` rather than overwriting it."""
    dag = Dag(
        schema_version=1,
        graph=GraphMetadata(id="logs", checkpointer="none"),
        entrypoint="a",
        nodes=(Node(id="a", verb="route"), Node(id="b", verb="route")),
        edges=(Edge(source="a", target="b"),),
        terminal_states=(END,),
    )
    compiled = compile_dag(dag)
    result = compiled.graph.invoke({"logs": ["pre-existing"]})
    assert result["logs"][0] == "pre-existing"
    assert any("[route:a]" in line for line in result["logs"])
    assert any("[route:b]" in line for line in result["logs"])


# ---------------------------------------------------------------------------
# Custom node behaviour through the compiled graph
# ---------------------------------------------------------------------------
def test_custom_node_update_merges_into_state():
    """A custom node's returned update is merged into the runtime state."""
    from dag_schema.verbs import CustomNodeSpec

    def handler(invocation):
        return NodeResult(update={"review_status": "COMPLETED", "logs": ["custom done"]})

    contract = build_default_contract()
    contract.register_custom_node(CustomNodeSpec(name="finisher", callable_path=""), handler=handler)
    dag = Dag(
        schema_version=1,
        graph=GraphMetadata(id="custom-flow", checkpointer="none"),
        entrypoint="finish",
        nodes=(Node(id="finish", custom="finisher"),),
        terminal_states=(END,),
    )
    compiled = compile_dag(dag, contract=contract)
    result = compiled.graph.invoke({"logs": []})
    assert result["review_status"] == "COMPLETED"
    assert "custom done" in result["logs"]


# ---------------------------------------------------------------------------
# Canonical pipeline: the migrated path loads and compiles without error
# ---------------------------------------------------------------------------
def test_canonical_pipeline_compiles_and_exposes_expected_nodes():
    dag = load_dag(
        PIPELINE,
        registry=default_predicate_registry(),
        custom_nodes=orchestrator_custom_nodes(),
        allow_cycles=True,
    )
    compiled = compile_dag(dag, repo_root=REPO_ROOT, interactive=False)
    assert compiled.entrypoint == "groomer"
    assert set(compiled.nodes) == {
        "groomer",
        "human_review",
        "planner",
        "code_writer",
        "memory_agent",
        "reviewer",
    }


def test_canonical_pipeline_reviewer_route_regression():
    """The canonical reviewer routing matches the legacy should_continue_reviewer."""
    dag = load_dag(
        PIPELINE,
        registry=default_predicate_registry(),
        custom_nodes=orchestrator_custom_nodes(),
        allow_cycles=True,
    )
    from dag_schema.routing import build_routing_table

    table = build_routing_table(dag)
    registry = default_predicate_registry()
    assert table.resolve("reviewer", {"review_status": "APPROVED"}, registry) == "planner"
    assert table.resolve("reviewer", {"review_status": "REJECTED"}, registry) == "code_writer"
    assert table.resolve("reviewer", {"review_status": "BLOCKED"}, registry) == END
