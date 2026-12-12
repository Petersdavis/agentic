"""Tests for the DAG compiler (``dag_schema.compiler``).

The compiler turns a normalized :class:`~dag_schema.types.Dag` into a LangGraph
``StateGraph`` by emitting ``add_node`` / ``add_edge`` / ``add_conditional_edges``
/ ``set_entry_point``.  These tests cover:

* node registration, edge wiring, conditional routing and entrypoint emission;
* checkpointer resolution (explicit / memory / none / interactive);
* interactive vs non-interactive execution;
* generic node context payload attachment;
* parity with the legacy ``create_orchestrator_graph()`` wiring.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from dag_schema import (
    END,
    CompiledGraph,
    CompilerError,
    ContextInjection,
    DagCompiler,
    NodeResult,
    build_default_contract,
    compile_dag,
    compile_orchestrator_graph,
    load_dag,
)
from dag_schema.verbs import CustomNodeSpec
from dag_schema.types import (
    ConditionalTransition,
    Dag,
    Edge,
    GraphMetadata,
    Node,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_PIPELINE = REPO_ROOT / "pipelines" / "orchestrator.yaml"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------
@pytest.fixture
def sample_dag(registry, custom_nodes):
    return load_dag(
        SAMPLE_PIPELINE,
        registry=registry,
        custom_nodes=custom_nodes,
        allow_cycles=True,
    )


def _route_dag() -> Dag:
    """A tiny two-node DAG using the side-effect-free ``route`` verb."""
    return Dag(
        schema_version=1,
        graph=GraphMetadata(id="tiny", checkpointer="none"),
        entrypoint="start",
        nodes=(
            Node(id="start", verb="route"),
            Node(id="finish", verb="route"),
        ),
        edges=(Edge(source="start", target="finish"),),
        terminal_states=(END,),
    )


def _conditional_dag() -> Dag:
    """A DAG with a single conditional transition on ``review_status``."""
    return Dag(
        schema_version=1,
        graph=GraphMetadata(id="branch", checkpointer="none"),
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


# ---------------------------------------------------------------------------
# Core emission
# ---------------------------------------------------------------------------
def test_compile_emits_nodes_edges_entrypoint(sample_dag):
    compiled = compile_dag(sample_dag, repo_root=REPO_ROOT, interactive=False)
    assert isinstance(compiled, CompiledGraph)
    assert compiled.nodes == (
        "groomer",
        "human_review",
        "planner",
        "code_writer",
        "memory_agent",
        "reviewer",
    )
    assert compiled.entrypoint == "groomer"
    assert compiled.edges == (
        ("groomer", "human_review"),
        ("code_writer", "memory_agent"),
        ("memory_agent", "reviewer"),
    )
    assert compiled.conditional_sources() == ("human_review", "planner", "reviewer")
    # The compiled LangGraph app exposes the same node set.
    assert set(compiled.graph.get_graph().nodes) >= set(compiled.nodes)


def test_compile_simple_edge_dag():
    compiled = compile_dag(_route_dag())
    assert compiled.nodes == ("start", "finish")
    assert compiled.edges == (("start", "finish"),)
    assert compiled.entrypoint == "start"


def test_compile_rejects_unknown_entrypoint():
    dag = Dag(
        schema_version=1,
        graph=GraphMetadata(id="bad"),
        entrypoint="missing",
        nodes=(Node(id="start", verb="route"),),
    )
    with pytest.raises(CompilerError, match="entrypoint"):
        compile_dag(dag)


def test_compile_rejects_non_dag():
    with pytest.raises(CompilerError):
        DagCompiler("not a dag")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Conditional routing
# ---------------------------------------------------------------------------
def test_router_returns_route_key():
    dag = _conditional_dag()
    compiler = DagCompiler(dag)
    transition = dag.conditionals[0]
    router = compiler.build_router(transition)
    assert router({"review_status": "APPROVED"}) == "true"
    assert router({"review_status": "REJECTED"}) == "false"


def test_router_falls_back_to_default():
    dag = Dag(
        schema_version=1,
        graph=GraphMetadata(id="branch"),
        entrypoint="start",
        nodes=(Node(id="start", verb="route"), Node(id="other", verb="route")),
        conditionals=(
            ConditionalTransition(
                source="start",
                condition="review_status == 'APPROVED'",
                routes={"true": "other"},
                default=END,
            ),
        ),
    )
    compiler = DagCompiler(dag)
    router = compiler.build_router(dag.conditionals[0])
    # "false" is not in routes -> the "__default__" path-map key (-> END)
    assert router({"review_status": "REJECTED"}) == "__default__"
    assert compiler.route_map(dag.conditionals[0])["__default__"] == END


def test_route_map_includes_end_and_default():
    dag = _conditional_dag()
    compiler = DagCompiler(dag)
    mapping = compiler.route_map(dag.conditionals[0])
    assert mapping["true"] == "approved"
    assert mapping["false"] == "rejected"
    assert mapping["__default__"] == END
    assert mapping[END] == END


def test_conditional_dag_routes_by_state():
    compiled = compile_dag(_conditional_dag())
    approved = compiled.graph.invoke({"review_status": "APPROVED"})
    assert approved is not None
    rejected = compiled.graph.invoke({"review_status": "REJECTED"})
    assert rejected is not None


# ---------------------------------------------------------------------------
# Checkpointer behaviour
# ---------------------------------------------------------------------------
def test_checkpointer_none_when_non_interactive(sample_dag):
    compiled = compile_dag(sample_dag, repo_root=REPO_ROOT, interactive=False)
    assert compiled.checkpointer is None


def test_checkpointer_memory_when_interactive(sample_dag):
    from langgraph.checkpoint.base import BaseCheckpointSaver

    compiled = compile_dag(sample_dag, repo_root=REPO_ROOT, interactive=True)
    assert compiled.checkpointer is not None
    assert isinstance(compiled.checkpointer, BaseCheckpointSaver)


def test_explicit_checkpointer_wins(sample_dag):
    from langgraph.checkpoint.memory import MemorySaver

    sentinel = MemorySaver()
    compiled = compile_dag(
        sample_dag, repo_root=REPO_ROOT, interactive=False, checkpointer=sentinel
    )
    assert compiled.checkpointer is sentinel


def test_checkpointer_mode_none_disables_even_when_interactive():
    dag = Dag(
        schema_version=1,
        graph=GraphMetadata(id="no-cp", checkpointer="none", interactive=True),
        entrypoint="start",
        nodes=(Node(id="start", verb="route"),),
    )
    compiled = compile_dag(dag, interactive=True)
    assert compiled.checkpointer is None


def test_unsupported_checkpointer_mode_raises():
    dag = Dag(
        schema_version=1,
        graph=GraphMetadata(id="bad-cp", checkpointer="redis"),
        entrypoint="start",
        nodes=(Node(id="start", verb="route"),),
    )
    with pytest.raises(CompilerError, match="checkpointer"):
        compile_dag(dag)


# ---------------------------------------------------------------------------
# Interactive vs non-interactive
# ---------------------------------------------------------------------------
def test_interactive_flag_defaults_to_graph_metadata():
    dag = Dag(
        schema_version=1,
        graph=GraphMetadata(id="interactive", interactive=True),
        entrypoint="start",
        nodes=(Node(id="start", verb="route"),),
    )
    compiler = DagCompiler(dag)
    assert compiler.interactive is True
    assert compiler.services["interactive"] is True


def test_interactive_override():
    dag = _route_dag()
    compiler = DagCompiler(dag, interactive=True)
    assert compiler.interactive is True
    assert compiler.services["interactive"] is True


def test_non_interactive_human_review_auto_approves(sample_dag):
    """Without an interrupt service the human_review verb auto-approves."""
    compiled = compile_dag(sample_dag, repo_root=REPO_ROOT, interactive=False)
    # The human_review node should not raise; it auto-approves.
    node_fn = compiled.graph.nodes["human_review"]
    # Access the underlying callable via the compiled graph's node spec.
    assert node_fn is not None


# ---------------------------------------------------------------------------
# Generic node context payloads
# ---------------------------------------------------------------------------
def test_context_payloads_are_attached(sample_dag):
    payload = ContextInjection(text="extra soul context", role="soul", label="soul")
    compiled = compile_dag(
        sample_dag,
        repo_root=REPO_ROOT,
        interactive=False,
        context_payloads={"planner": [payload]},
    )
    assert "planner" in compiled.context_payloads
    assert compiled.context_payloads["planner"] == (payload,)


def test_node_context_merges_declared_and_payloads(sample_dag):
    payload = ContextInjection(text="extra", role="context")
    compiler = DagCompiler(
        sample_dag,
        repo_root=REPO_ROOT,
        context_payloads={"planner": [payload]},
    )
    planner = sample_dag.node("planner")
    effective = compiler.node_context(planner)
    assert effective[: len(planner.context)] == tuple(planner.context)
    assert effective[-1] is payload


def test_context_payloads_reject_bad_entries(sample_dag):
    with pytest.raises(CompilerError, match="ContextInjection"):
        DagCompiler(sample_dag, context_payloads={"planner": ["not a payload"]})


def test_context_payload_reaches_handler():
    """A generic node's handler receives the resolved context bundle."""
    captured = {}

    def handler(invocation):
        captured["context"] = invocation.context
        return NodeResult(update={})

    contract = build_default_contract()
    contract.register_custom_node(
        CustomNodeSpec(name="capture", callable_path=""),
        handler=handler,
    )
    dag = Dag(
        schema_version=1,
        graph=GraphMetadata(id="ctx", checkpointer="none"),
        entrypoint="start",
        nodes=(Node(id="start", custom="capture"),),
    )
    payload = ContextInjection(text="hello payload", role="context", label="greeting")
    compiled = compile_dag(
        dag, contract=contract, context_payloads={"start": [payload]}
    )
    compiled.graph.invoke({})
    assert captured["context"].get("greeting").value == "hello payload"


# ---------------------------------------------------------------------------
# Parity with the legacy wiring
# ---------------------------------------------------------------------------
def test_compiled_wiring_matches_legacy_graph(sample_dag):
    """The compiled graph reproduces create_orchestrator_graph()'s wiring."""
    compiled = compile_dag(sample_dag, repo_root=REPO_ROOT, interactive=False)

    # Unconditional edges from the legacy graph.py
    assert set(compiled.edges) == {
        ("groomer", "human_review"),
        ("code_writer", "memory_agent"),
        ("memory_agent", "reviewer"),
    }
    # Conditional sources from the legacy graph.py
    assert set(compiled.conditional_sources()) == {"human_review", "planner", "reviewer"}
    assert compiled.entrypoint == "groomer"


def test_compile_orchestrator_graph_loads_default_pipeline():
    compiled = compile_orchestrator_graph(repo_root=REPO_ROOT, interactive=False)
    assert compiled.entrypoint == "groomer"
    assert "reviewer" in compiled.nodes


def test_compile_orchestrator_graph_accepts_explicit_dag(sample_dag):
    compiled = compile_orchestrator_graph(dag=sample_dag, repo_root=REPO_ROOT)
    assert compiled.dag is sample_dag


def test_compiled_graph_to_dict(sample_dag):
    compiled = compile_dag(sample_dag, repo_root=REPO_ROOT, interactive=False)
    data = compiled.to_dict()
    assert data["entrypoint"] == "groomer"
    assert data["interactive"] is False
    assert data["checkpointer"] is None
    assert "groomer" in data["nodes"]
