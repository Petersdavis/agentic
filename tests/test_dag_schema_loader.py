"""Tests for the YAML loader, normalized model, layout separation and sample pipeline."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest

from dag_schema import (
    END,
    SCHEMA_VERSION,
    Dag,
    DagLoadError,
    DagValidationError,
    build_dag,
    extract_layout,
    layout_for_dag,
    load_dag,
    load_dag_with_layout,
    merge_layout,
    parse_yaml,
    read_yaml,
    strip_layout,
)
from dag_schema.types import normalize_route_key, normalize_target

REPO_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_PIPELINE = REPO_ROOT / "pipelines" / "orchestrator.yaml"


# ---------------------------------------------------------------------------
# Normalization helpers
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "raw,expected",
    [
        (None, END),
        ("END", END),
        ("end", END),
        ("__end__", END),
        ("planner", "planner"),
    ],
)
def test_normalize_target(raw, expected):
    assert normalize_target(raw) == expected


@pytest.mark.parametrize(
    "raw,expected",
    [
        (True, "true"),
        (False, "false"),
        ("yes", "true"),
        ("no", "false"),
        ("APPROVED", "approved"),
    ],
)
def test_normalize_route_key(raw, expected):
    assert normalize_route_key(raw) == expected


# ---------------------------------------------------------------------------
# build_dag / load_dag
# ---------------------------------------------------------------------------
def test_build_dag_normalizes_minimal_document(minimal_doc, registry):
    dag = build_dag(minimal_doc, registry=registry)
    assert isinstance(dag, Dag)
    assert dag.schema_version == SCHEMA_VERSION
    assert dag.entrypoint == "start_node"
    assert dag.node_ids() == ("start_node", "finish_node")
    assert dag.graph.id == "minimal"
    assert dag.terminal_states == (END,)
    assert dag.is_terminal(END)
    assert not dag.is_terminal("start_node")


def test_build_dag_raises_on_invalid(minimal_doc, registry):
    doc = copy.deepcopy(minimal_doc)
    doc["entrypoint"] = "ghost"
    with pytest.raises(DagValidationError) as excinfo:
        build_dag(doc, registry=registry)
    assert "unknown entrypoint node" in str(excinfo.value)


def test_build_dag_normalizes_retry_timeout_context(minimal_doc, registry):
    doc = copy.deepcopy(minimal_doc)
    doc["nodes"][0]["retry"] = {"max_attempts": 3, "backoff_seconds": 1.5, "on_exhausted": "blocked"}
    doc["nodes"][0]["timeout"] = {"seconds": 30, "on_timeout": "abort"}
    doc["nodes"][0]["context"] = [
        {"file": "soul.md", "role": "system_prompt"},
        {"text": "free-form", "role": "context"},
        {"state_key": "feedback", "optional": True},
    ]
    dag = build_dag(doc, registry=registry)
    node = dag.node("start_node")
    assert node.retry.max_attempts == 3
    assert node.retry.backoff_seconds == 1.5
    assert node.retry.on_exhausted == "blocked"
    assert node.timeout.seconds == 30
    assert node.timeout.on_timeout == "abort"
    assert [c.role for c in node.context] == ["system_prompt", "context", "context"]
    assert node.context[2].state_key == "feedback"
    assert node.context[2].optional is True


def test_build_dag_normalizes_conditionals(minimal_doc, registry):
    doc = copy.deepcopy(minimal_doc)
    doc["conditionals"] = [
        {
            "from": "start_node",
            "condition": "review_approved",
            "routes": {"approved": "finish_node", "rejected": "END"},
            "default": "END",
        }
    ]
    dag = build_dag(doc, registry=registry)
    (conditional,) = dag.conditionals
    assert conditional.source == "start_node"
    assert conditional.routes == {"approved": "finish_node", "rejected": END}
    assert conditional.default == END
    assert dag.conditionals_from("start_node") == (conditional,)


def test_dag_to_dict_roundtrip(minimal_doc, registry):
    dag = build_dag(minimal_doc, registry=registry)
    payload = dag.to_dict()
    assert payload["schema_version"] == SCHEMA_VERSION
    assert payload["entrypoint"] == "start_node"
    assert payload["nodes"][0]["id"] == "start_node"
    # Re-building from the serialized form must succeed.
    rebuilt = build_dag(payload, registry=registry)
    assert rebuilt.node_ids() == dag.node_ids()


def test_node_kind_and_lookup(minimal_doc, registry, custom_nodes):
    doc = copy.deepcopy(minimal_doc)
    doc["nodes"].append({"id": "groom", "custom": "groomer"})
    dag = build_dag(doc, registry=registry, custom_nodes=custom_nodes)
    assert dag.node("groom").kind == "custom"
    assert dag.node("groom").is_custom
    assert dag.node("start_node").kind == "generic"
    with pytest.raises(KeyError):
        dag.node("missing")


def test_parse_yaml_invalid_raises():
    with pytest.raises(DagLoadError):
        parse_yaml("key: [unclosed")


def test_read_yaml_missing_file(tmp_path):
    with pytest.raises(DagLoadError):
        read_yaml(tmp_path / "nope.yaml")


def test_load_dag_from_file(tmp_path, minimal_doc, registry):
    import yaml

    path = tmp_path / "pipeline.yaml"
    path.write_text(yaml.safe_dump(minimal_doc), encoding="utf-8")
    dag = load_dag(path, registry=registry)
    assert dag.entrypoint == "start_node"


def test_load_dag_non_mapping_root(tmp_path, registry):
    path = tmp_path / "pipeline.yaml"
    path.write_text("- just\n- a\n- list\n", encoding="utf-8")
    with pytest.raises(DagValidationError):
        load_dag(path, registry=registry)


# ---------------------------------------------------------------------------
# Layout separation
# ---------------------------------------------------------------------------
def test_layout_is_stripped_from_execution_model(minimal_doc, registry):
    doc = copy.deepcopy(minimal_doc)
    doc["layout"] = {
        "nodes": {"start_node": {"x": 10, "y": 20}},
        "viewport": {"x": 1, "y": 2, "zoom": 0.5},
        "metadata": {"editor": "test"},
    }
    dag = build_dag(doc, registry=registry)
    assert "layout" not in dag.to_dict()
    assert "layout" not in dag.graph.metadata

    layout = extract_layout(doc)
    assert layout.nodes["start_node"].x == 10
    assert layout.viewport.zoom == 0.5
    assert layout.metadata["editor"] == "test"


def test_extract_layout_absent_returns_empty(minimal_doc):
    layout = extract_layout(minimal_doc)
    assert layout.nodes == {}
    assert layout.edges == ()
    assert layout.groups == {}


def test_extract_layout_full_block(minimal_doc):
    doc = copy.deepcopy(minimal_doc)
    doc["layout"] = {
        "viewport": {"x": 5, "y": 6, "zoom": 2.0},
        "groups": {"g1": {"label": "Group", "color": "#fff"}},
        "nodes": {"start_node": {"x": 1, "y": 2, "width": 100, "height": 50, "group": "g1"}},
        "edges": [{"from": "start_node", "to": "finish_node", "style": "dashed", "waypoints": [[1, 2]]}],
        "metadata": {"revision": 3},
    }
    layout = extract_layout(doc)
    node = layout.nodes["start_node"]
    assert (node.x, node.y, node.width, node.height, node.group) == (1.0, 2.0, 100.0, 50.0, "g1")
    assert layout.groups["g1"].label == "Group"
    assert layout.edges[0].style == "dashed"
    assert layout.edges[0].waypoints == ((1.0, 2.0),)
    assert layout.metadata["revision"] == 3


def test_merge_and_strip_layout(minimal_doc):
    layout = extract_layout({"layout": {"nodes": {"start_node": {"x": 3, "y": 4}}}})
    merged = merge_layout(minimal_doc, layout)
    assert merged["layout"]["nodes"]["start_node"]["x"] == 3.0
    assert "layout" not in strip_layout(merged)
    # Execution keys are preserved verbatim.
    assert merged["entrypoint"] == minimal_doc["entrypoint"]


def test_layout_for_dag_fills_missing_nodes(minimal_doc, registry):
    dag = build_dag(minimal_doc, registry=registry)
    layout = layout_for_dag(dag)
    assert set(layout.nodes) == set(dag.node_ids())
    xs = [layout.nodes[n].x for n in dag.node_ids()]
    assert xs == sorted(xs)


# ---------------------------------------------------------------------------
# Sample pipeline: describes the current orchestrator flow
# ---------------------------------------------------------------------------
def test_sample_pipeline_exists():
    assert SAMPLE_PIPELINE.exists(), f"missing sample pipeline at {SAMPLE_PIPELINE}"


def test_sample_pipeline_loads(registry, custom_nodes):
    dag, layout = load_dag_with_layout(
        SAMPLE_PIPELINE, registry=registry, custom_nodes=custom_nodes
    )
    assert dag.schema_version == SCHEMA_VERSION
    assert dag.graph.id == "orchestrator"
    assert dag.entrypoint == "groomer"
    assert dag.node_ids() == (
        "groomer",
        "human_review",
        "planner",
        "code_writer",
        "memory_agent",
        "reviewer",
    )
    assert END in dag.terminal_states
    # Layout covers every node and is not part of the execution model.
    assert set(layout.nodes) == set(dag.node_ids())
    assert "layout" not in dag.to_dict()


def test_sample_pipeline_matches_current_graph_wiring(registry, custom_nodes):
    """The YAML must reproduce create_orchestrator_graph()'s edges exactly."""
    dag = load_dag(SAMPLE_PIPELINE, registry=registry, custom_nodes=custom_nodes)

    # Unconditional edges from graph.py
    plain = {(e.source, e.target) for e in dag.edges}
    assert plain == {
        ("groomer", "human_review"),
        ("code_writer", "memory_agent"),
        ("memory_agent", "reviewer"),
    }

    # Conditional edges from graph.py
    conditionals = {c.source: c for c in dag.conditionals}
    assert set(conditionals) == {"human_review", "planner", "reviewer"}

    groomer_route = conditionals["human_review"]
    assert groomer_route.routes == {"approved": "planner", "rejected": "groomer"}

    planner_route = conditionals["planner"]
    assert planner_route.routes == {"exhausted": END, "has_task": "code_writer"}

    reviewer_route = conditionals["reviewer"]
    assert reviewer_route.routes == {
        "approved": "planner",
        "rejected": "code_writer",
        "blocked": END,
    }
    assert reviewer_route.default == END


def test_sample_pipeline_uses_generic_and_custom_nodes(registry, custom_nodes):
    dag = load_dag(SAMPLE_PIPELINE, registry=registry, custom_nodes=custom_nodes)
    generic = {n.id: n.verb for n in dag.nodes if not n.is_custom}
    custom = {n.id: n.custom for n in dag.nodes if n.is_custom}
    assert generic == {
        "human_review": "human_review",
        "code_writer": "workspace_edit",
        "memory_agent": "llm_prompt",
        "reviewer": "review",
    }
    assert custom == {"groomer": "groomer", "planner": "planner"}


def test_sample_pipeline_declares_retry_and_timeout(registry, custom_nodes):
    dag = load_dag(SAMPLE_PIPELINE, registry=registry, custom_nodes=custom_nodes)
    writer = dag.node("code_writer")
    assert writer.retry is not None and writer.retry.max_attempts == 3
    assert writer.timeout is not None and writer.timeout.seconds > 0
    for node in dag.nodes:
        assert node.timeout is not None, f"{node.id} should declare a timeout"


def test_sample_pipeline_context_injection(registry, custom_nodes):
    dag = load_dag(SAMPLE_PIPELINE, registry=registry, custom_nodes=custom_nodes)
    writer = dag.node("code_writer")
    roles = {c.role for c in writer.context}
    assert {"system_prompt", "instructions", "memory", "feedback"} <= roles
    files = {c.file for c in writer.context if c.file}
    assert "AGENTS.md" in files


def test_sample_pipeline_conditionals_evaluate_against_state(registry, custom_nodes):
    from dag_schema import evaluate_condition

    dag = load_dag(SAMPLE_PIPELINE, registry=registry, custom_nodes=custom_nodes)
    reviewer_route = dag.conditionals_from("reviewer")[0]

    approved = evaluate_condition(reviewer_route.condition, {"review_status": "APPROVED"}, registry)
    assert reviewer_route.routes[approved] == "planner"

    rejected = evaluate_condition(reviewer_route.condition, {"review_status": "REJECTED"}, registry)
    assert reviewer_route.routes[rejected] == "code_writer"

    blocked = evaluate_condition(reviewer_route.condition, {"review_status": "BLOCKED"}, registry)
    assert reviewer_route.routes[blocked] == END

    planner_route = dag.conditionals_from("planner")[0]
    exhausted = evaluate_condition(
        planner_route.condition, {"current_task_id": "", "review_status": "COMPLETED"}, registry
    )
    assert planner_route.routes[exhausted] == END
