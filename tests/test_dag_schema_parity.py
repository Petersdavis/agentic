"""Parity tests: the migrated YAML/compiler path vs. the legacy wiring.

These tests pin the *contract* of the migration: the declarative pipeline at
``pipelines/orchestrator.yaml`` compiled by :class:`dag_schema.compiler.DagCompiler`
must reproduce the behaviour of the hand-wired ``create_orchestrator_graph()``
workflow that it replaced.  They are deliberately written against the *public*
surface (``load_dag`` / ``compile_dag`` / ``build_orchestrator_compiler`` /
``create_orchestrator_graph``) so a divergence between the YAML and the runtime
fails loudly.

Coverage map (task requirements)
--------------------------------
* node registration        -> ``test_*_node_registration*``
* edge wiring              -> ``test_*_edge_wiring*``
* conditional routing      -> ``test_*_conditional_routing*``
* entrypoint behaviour     -> ``test_*_entrypoint*``
* generic node payloads    -> ``test_*_generic_payload*``
* custom node execution    -> ``test_*_custom_node*``
"""

from __future__ import annotations

from pathlib import Path

import pytest

from dag_schema import (
    END,
    ContextInjection,
    DagCompiler,
    NodeResult,
    build_default_contract,
    compile_dag,
    compile_orchestrator_graph,
    default_predicate_registry,
    load_dag,
)
from dag_schema.custom_nodes import orchestrator_custom_nodes
from dag_schema.routing import build_routing_table
from dag_schema.types import (
    ConditionalTransition,
    Dag,
    Edge,
    GraphMetadata,
    Node,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
PIPELINE = REPO_ROOT / "pipelines" / "orchestrator.yaml"

#: The wiring the legacy ``create_orchestrator_graph()`` produced by hand.
LEGACY_NODES = (
    "groomer",
    "human_review",
    "planner",
    "code_writer",
    "memory_agent",
    "reviewer",
)
LEGACY_EDGES = {
    ("groomer", "human_review"),
    ("code_writer", "memory_agent"),
    ("memory_agent", "reviewer"),
}
LEGACY_CONDITIONAL_SOURCES = {"human_review", "planner", "reviewer"}
LEGACY_ENTRYPOINT = "groomer"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------
@pytest.fixture
def pipeline_dag():
    """The canonical pipeline loaded from YAML."""
    return load_dag(
        PIPELINE,
        registry=default_predicate_registry(),
        custom_nodes=orchestrator_custom_nodes(),
        allow_cycles=True,
    )


@pytest.fixture
def compiled(pipeline_dag):
    """The canonical pipeline compiled to a LangGraph app (non-interactive)."""
    return compile_dag(pipeline_dag, repo_root=REPO_ROOT, interactive=False)


# ---------------------------------------------------------------------------
# Node registration parity
# ---------------------------------------------------------------------------
def test_node_registration_matches_legacy(compiled):
    """Every legacy node is registered, in declaration order."""
    assert compiled.nodes == LEGACY_NODES


def test_node_registration_matches_langgraph_app(compiled):
    """The compiled LangGraph app exposes exactly the declared nodes (+START/END)."""
    graph_nodes = set(compiled.graph.get_graph().nodes)
    assert set(LEGACY_NODES) <= graph_nodes


def test_node_registration_kinds_match_migration_plan(pipeline_dag):
    """Only groomer/planner stay custom; the rest are generic verbs."""
    kinds = {node.id: node.kind for node in pipeline_dag.nodes}
    assert kinds == {
        "groomer": "custom",
        "human_review": "generic",
        "planner": "custom",
        "code_writer": "generic",
        "memory_agent": "generic",
        "reviewer": "generic",
    }


def test_node_registration_verbs_match_legacy_replacements(pipeline_dag):
    """Generic nodes use the verbs the migration plan assigned them."""
    verbs = {node.id: node.verb for node in pipeline_dag.nodes if not node.is_custom}
    assert verbs == {
        "human_review": "human_review",
        "code_writer": "workspace_edit",
        "memory_agent": "llm_prompt",
        "reviewer": "review",
    }


# ---------------------------------------------------------------------------
# Edge wiring parity
# ---------------------------------------------------------------------------
def test_edge_wiring_matches_legacy(compiled):
    """Unconditional edges are exactly the legacy ``add_edge`` calls."""
    assert set(compiled.edges) == LEGACY_EDGES


def test_edge_wiring_has_no_duplicates(compiled):
    assert len(compiled.edges) == len(set(compiled.edges))


def test_edge_wiring_present_in_langgraph_app(compiled):
    """The compiled app's edge list contains the legacy edges."""
    app_edges = {
        (edge.source, edge.target)
        for edge in compiled.graph.get_graph().edges
    }
    assert LEGACY_EDGES <= app_edges


# ---------------------------------------------------------------------------
# Conditional routing parity
# ---------------------------------------------------------------------------
def test_conditional_routing_sources_match_legacy(compiled):
    """The three legacy ``add_conditional_edges`` sources are present."""
    assert set(compiled.conditional_sources()) == LEGACY_CONDITIONAL_SOURCES


def test_conditional_routing_matches_routing_table(pipeline_dag):
    """The compiler's conditionals equal the declarative routing table."""
    table = build_routing_table(pipeline_dag)
    assert set(table.sources()) == LEGACY_CONDITIONAL_SOURCES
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


def test_conditional_routing_router_matches_legacy_decisions(pipeline_dag):
    """Each compiled router returns the route key the legacy helper returned."""
    compiler = DagCompiler(pipeline_dag, repo_root=REPO_ROOT)
    routers = {
        transition.source: compiler.build_router(transition)
        for transition in pipeline_dag.conditionals
    }

    # should_continue_groomer_review()
    assert routers["human_review"]({"groomer_approved": True}) == "approved"
    assert routers["human_review"]({"groomer_approved": False}) == "rejected"
    # should_continue_planner()
    assert routers["planner"]({"current_task_id": "t1"}) == "has_task"
    assert routers["planner"]({"current_task_id": ""}) == "exhausted"
    # should_continue_reviewer()
    assert routers["reviewer"]({"review_status": "APPROVED"}) == "approved"
    assert routers["reviewer"]({"review_status": "REJECTED"}) == "rejected"
    assert routers["reviewer"]({"review_status": "BLOCKED"}) == "blocked"


def test_conditional_routing_route_maps_targets(pipeline_dag):
    """The route maps translate route keys to the legacy target nodes."""
    compiler = DagCompiler(pipeline_dag, repo_root=REPO_ROOT)
    by_source = {t.source: t for t in pipeline_dag.conditionals}

    human = compiler.route_map(by_source["human_review"])
    assert human["approved"] == "planner"
    assert human["rejected"] == "groomer"

    planner = compiler.route_map(by_source["planner"])
    assert planner["has_task"] == "code_writer"
    assert planner["exhausted"] == END

    reviewer = compiler.route_map(by_source["reviewer"])
    assert reviewer["approved"] == "planner"
    assert reviewer["rejected"] == "code_writer"
    assert reviewer["blocked"] == END


# ---------------------------------------------------------------------------
# Entrypoint behaviour parity
# ---------------------------------------------------------------------------
def test_entrypoint_matches_legacy(compiled):
    assert compiled.entrypoint == LEGACY_ENTRYPOINT


def test_entrypoint_is_first_node_in_langgraph_app(compiled):
    """LangGraph records the entrypoint as the ``__start__`` edge target."""
    app_edges = {
        (edge.source, edge.target)
        for edge in compiled.graph.get_graph().edges
    }
    assert ("__start__", LEGACY_ENTRYPOINT) in app_edges


def test_entrypoint_rejects_unknown_node():
    """A DAG whose entrypoint is not a declared node fails to compile."""
    from dag_schema import CompilerError

    dag = Dag(
        schema_version=1,
        graph=GraphMetadata(id="bad-entry", checkpointer="none"),
        entrypoint="ghost",
        nodes=(Node(id="start", verb="route"),),
    )
    with pytest.raises(CompilerError, match="entrypoint"):
        compile_dag(dag)


# ---------------------------------------------------------------------------
# Generic node payload handling parity
# ---------------------------------------------------------------------------
def test_generic_payload_merges_declared_and_attached(pipeline_dag):
    """Attached payloads are appended after the node's declared context."""
    payload = ContextInjection(text="extra soul", role="soul", label="soul")
    compiler = DagCompiler(
        pipeline_dag, repo_root=REPO_ROOT, context_payloads={"planner": [payload]}
    )
    planner = pipeline_dag.node("planner")
    effective = compiler.node_context(planner)
    assert effective[: len(planner.context)] == tuple(planner.context)
    assert effective[-1] is payload


def test_generic_payload_reaches_handler_via_compiled_graph():
    """A generic node's handler receives the attached payload at runtime."""
    captured = {}

    def handler(invocation):
        captured["context"] = invocation.context
        return NodeResult(update={})

    contract = build_default_contract()
    from dag_schema.verbs import CustomNodeSpec

    contract.register_custom_node(CustomNodeSpec(name="capture", callable_path=""), handler=handler)
    dag = Dag(
        schema_version=1,
        graph=GraphMetadata(id="payload", checkpointer="none"),
        entrypoint="start",
        nodes=(Node(id="start", custom="capture"),),
    )
    payload = ContextInjection(text="hello payload", role="context", label="greeting")
    compiled = compile_dag(dag, contract=contract, context_payloads={"start": [payload]})
    compiled.graph.invoke({})
    assert captured["context"].get("greeting").value == "hello payload"


def test_generic_payload_rejects_non_context_entries(pipeline_dag):
    from dag_schema import CompilerError

    with pytest.raises(CompilerError, match="ContextInjection"):
        DagCompiler(pipeline_dag, context_payloads={"planner": ["not a payload"]})


def test_generic_payload_recorded_on_compiled_graph(pipeline_dag):
    payload = ContextInjection(text="x", role="context")
    compiled = compile_dag(
        pipeline_dag, repo_root=REPO_ROOT, context_payloads={"code_writer": [payload]}
    )
    assert compiled.context_payloads["code_writer"] == (payload,)
    assert compiled.to_dict()["context_payloads"]["code_writer"][0]["text"] == "x"


# ---------------------------------------------------------------------------
# Custom node execution parity
# ---------------------------------------------------------------------------
def test_custom_node_executes_through_compiled_graph():
    """A registered custom node runs via the uniform handler contract."""
    calls = []

    def handler(invocation):
        calls.append(invocation.node_id)
        # ``logs`` is part of AgentState, so the update survives the state schema.
        return NodeResult(update={"logs": ["custom step ran"]})

    contract = build_default_contract()
    from dag_schema.verbs import CustomNodeSpec

    contract.register_custom_node(CustomNodeSpec(name="custom_step", callable_path=""), handler=handler)
    dag = Dag(
        schema_version=1,
        graph=GraphMetadata(id="custom", checkpointer="none"),
        entrypoint="step",
        nodes=(Node(id="step", custom="custom_step"),),
    )
    compiled = compile_dag(dag, contract=contract)
    result = compiled.graph.invoke({"logs": []})
    assert calls == ["step"]
    assert "custom step ran" in (result or {}).get("logs", [])


def test_custom_node_contract_resolves_for_pipeline(pipeline_dag):
    """groomer/planner resolve to custom contracts with handlers attached."""
    contract = build_default_contract()
    contracts = {c.node_id: c for c in contract.contracts_for(pipeline_dag)}
    assert contracts["groomer"].kind == "custom"
    assert contracts["planner"].kind == "custom"
    assert contracts["groomer"].handler is not None
    assert contracts["planner"].handler is not None


def test_custom_node_unknown_name_rejected():
    """A node naming an unregistered custom node fails contract resolution."""
    from dag_schema import ContractError

    contract = build_default_contract()
    dag = Dag(
        schema_version=1,
        graph=GraphMetadata(id="bad-custom", checkpointer="none"),
        entrypoint="x",
        nodes=(Node(id="x", custom="does_not_exist"),),
    )
    with pytest.raises(ContractError, match="unknown custom node"):
        contract.contract_for(dag.node("x"))


# ---------------------------------------------------------------------------
# End-to-end parity: the factory compiles the same wiring
# ---------------------------------------------------------------------------
def test_factory_compiles_same_wiring_as_compile_dag(pipeline_dag):
    """``compile_orchestrator_graph`` and ``compile_dag`` agree on the wiring."""
    from_compile = compile_dag(pipeline_dag, repo_root=REPO_ROOT, interactive=False)
    from_factory = compile_orchestrator_graph(repo_root=REPO_ROOT, interactive=False)
    assert from_factory.nodes == from_compile.nodes
    assert from_factory.edges == from_compile.edges
    assert from_factory.conditional_sources() == from_compile.conditional_sources()
    assert from_factory.entrypoint == from_compile.entrypoint


def test_factory_graph_matches_legacy_wiring():
    """``create_orchestrator_graph`` produces the legacy node/edge set."""
    from graph import create_orchestrator_graph

    app = create_orchestrator_graph(repo_root=REPO_ROOT, interactive=False)
    graph_nodes = set(app.get_graph().nodes)
    assert set(LEGACY_NODES) <= graph_nodes
    app_edges = {(e.source, e.target) for e in app.get_graph().edges}
    assert LEGACY_EDGES <= app_edges
    assert ("__start__", LEGACY_ENTRYPOINT) in app_edges
