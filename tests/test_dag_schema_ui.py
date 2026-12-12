"""Tests for the frontend-editable UI contract (``dag_schema.ui``).

Covers:
* the UI JSON shape derived from the YAML schema;
* strict separation of execution metadata from layout metadata;
* coordinates, grouping, labels and edge styling;
* the save format round trip (YAML -> UI JSON -> YAML) preserving semantics.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from dag_schema import (
    END,
    UI_DOCUMENT_KEYS,
    UI_EXECUTION_KEYS,
    UI_SCHEMA_VERSION,
    Dag,
    Layout,
    NodeLayout,
    UiContractError,
    UiDocument,
    build_dag,
    build_ui_document,
    default_predicate_registry,
    extract_layout,
    load_dag,
    parse_ui_document,
    read_yaml,
    ui_document_from_dag,
    ui_document_to_yaml_doc,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_PIPELINE = REPO_ROOT / "pipelines" / "orchestrator.yaml"


@pytest.fixture
def raw_doc():
    return read_yaml(SAMPLE_PIPELINE)


@pytest.fixture
def ui_doc(raw_doc):
    return build_ui_document(raw_doc)


# ---------------------------------------------------------------------------
# Shape
# ---------------------------------------------------------------------------
def test_ui_document_has_exactly_two_blocks(ui_doc):
    payload = ui_doc.to_dict()
    assert set(payload) == set(UI_DOCUMENT_KEYS)
    assert payload["ui_schema_version"] == UI_SCHEMA_VERSION
    assert payload["schema_version"] == 1
    assert set(payload["execution"]) <= set(UI_EXECUTION_KEYS)
    assert "layout" not in payload["execution"]


def test_ui_document_is_json_serializable(ui_doc):
    text = json.dumps(ui_doc.to_dict())
    assert json.loads(text)["execution"]["entrypoint"] == "groomer"


def test_execution_block_matches_yaml_minus_layout(raw_doc, ui_doc):
    expected = {k: v for k, v in raw_doc.items() if k != "layout"}
    assert ui_doc.execution == expected


def test_layout_block_matches_yaml_layout(raw_doc, ui_doc):
    expected = extract_layout(raw_doc)
    assert ui_doc.layout.to_dict() == expected.to_dict()


def test_build_ui_document_rejects_non_mapping():
    with pytest.raises(UiContractError):
        build_ui_document(["not", "a", "mapping"])


# ---------------------------------------------------------------------------
# Execution vs layout separation
# ---------------------------------------------------------------------------
def test_layout_never_leaks_into_execution(ui_doc):
    assert "layout" not in ui_doc.execution
    for node in ui_doc.execution["nodes"]:
        assert "x" not in node and "y" not in node and "group" not in node


def test_execution_metadata_never_leaks_into_layout(ui_doc):
    layout = ui_doc.layout.to_dict()
    assert set(layout) == {"nodes", "edges", "groups", "viewport", "metadata"}
    for entry in layout["nodes"].values():
        assert "verb" not in entry and "args" not in entry and "custom" not in entry


def test_moving_a_node_does_not_change_execution(ui_doc):
    before = copy.deepcopy(ui_doc.execution)
    payload = ui_doc.to_dict()
    payload["layout"]["nodes"]["planner"]["x"] = 9999
    payload["layout"]["nodes"]["planner"]["y"] = -42
    reparsed = parse_ui_document(payload)
    assert reparsed.execution == before
    assert reparsed.layout.nodes["planner"].x == 9999
    assert reparsed.layout.nodes["planner"].y == -42


def test_dag_never_contains_layout(raw_doc):
    dag = build_dag(raw_doc, registry=default_predicate_registry(), allow_cycles=True)
    assert "layout" not in dag.to_dict()


# ---------------------------------------------------------------------------
# Coordinates, grouping, labels, edge styling
# ---------------------------------------------------------------------------
def test_every_node_has_coordinates(ui_doc):
    for node in ui_doc.nodes():
        assert node.layout, f"node {node.id} has no layout"
        assert isinstance(node.layout["x"], float)
        assert isinstance(node.layout["y"], float)


def test_missing_layout_is_auto_placed(minimal_doc):
    ui = build_ui_document(minimal_doc)
    assert set(ui.layout.nodes) == {"start_node", "finish_node"}
    assert ui.layout.nodes["start_node"].x < ui.layout.nodes["finish_node"].x


def test_groups_are_exposed(ui_doc):
    groups = ui_doc.layout.groups
    assert set(groups) == {"grooming", "execution"}
    assert groups["grooming"].label == "Backlog grooming"
    assert ui_doc.node("groomer").layout["group"] == "grooming"
    assert ui_doc.node("planner").layout["group"] == "execution"


def test_node_labels_come_from_execution(ui_doc):
    assert ui_doc.node("groomer").label == "Backlog Groomer"
    assert ui_doc.node("reviewer").label == "Reviewer"


def test_node_kind_and_verb(ui_doc):
    assert ui_doc.node("groomer").kind == "custom"
    assert ui_doc.node("groomer").custom == "groomer"
    assert ui_doc.node("reviewer").kind == "generic"
    assert ui_doc.node("reviewer").verb == "review"


def test_node_context_roles_are_summarized(ui_doc):
    roles = ui_doc.node("code_writer").context_roles
    assert "system_prompt" in roles
    assert "instructions" in roles


def test_edge_styling_is_exposed(ui_doc):
    styled = {
        (e.source, e.target): e.to_dict()
        for e in ui_doc.layout.edges
    }
    assert styled[("reviewer", "code_writer")]["style"] == "dashed"
    assert styled[("reviewer", "code_writer")]["color"] == "#d9534f"
    assert styled[("groomer", "human_review")]["style"] == "solid"


def test_ui_edges_flatten_conditionals(ui_doc):
    edges = ui_doc.edges()
    conditional = [e for e in edges if e.kind == "conditional"]
    plain = [e for e in edges if e.kind == "edge"]
    assert len(plain) == 3
    reviewer_routes = {(e.label, e.target) for e in conditional if e.source == "reviewer"}
    assert ("approved", "planner") in reviewer_routes
    assert ("rejected", "code_writer") in reviewer_routes
    assert ("blocked", END) in reviewer_routes
    assert ("default", END) in reviewer_routes


def test_ui_edge_carries_condition(ui_doc):
    edge = next(e for e in ui_doc.edges() if e.source == "human_review" and e.label == "approved")
    assert edge.condition == "groomer_approved"
    assert edge.routes == {"approved": "planner"}


def test_ui_edge_layout_attached(ui_doc):
    edge = next(e for e in ui_doc.edges() if e.source == "reviewer" and e.target == "code_writer")
    assert edge.layout["style"] == "dashed"


def test_ui_node_lookup_unknown(ui_doc):
    with pytest.raises(KeyError):
        ui_doc.node("does_not_exist")


# ---------------------------------------------------------------------------
# Save format round trip
# ---------------------------------------------------------------------------
def test_ui_document_to_yaml_doc_round_trips(raw_doc, ui_doc):
    back = ui_document_to_yaml_doc(ui_doc)
    assert set(back) == set(raw_doc)
    assert back["entrypoint"] == raw_doc["entrypoint"]
    assert back["nodes"] == raw_doc["nodes"]
    assert back["edges"] == raw_doc["edges"]
    assert back["conditionals"] == raw_doc["conditionals"]
    # The YAML layout block is sparse (no ``id`` on groups, no ``null`` fields)
    # but must normalize back to exactly the same layout.
    assert extract_layout(back).to_dict() == ui_doc.layout.to_dict()


def test_round_trip_preserves_execution_semantics(raw_doc, ui_doc):
    original = build_dag(raw_doc, registry=default_predicate_registry(), allow_cycles=True)
    saved = ui_document_to_yaml_doc(ui_doc)
    reloaded = build_dag(saved, registry=default_predicate_registry(), allow_cycles=True)
    assert reloaded.to_dict() == original.to_dict()


def test_round_trip_through_json(raw_doc, ui_doc):
    payload = json.loads(json.dumps(ui_doc.to_dict()))
    reparsed = parse_ui_document(payload)
    assert reparsed.execution == ui_doc.execution
    assert reparsed.layout.to_dict() == ui_doc.layout.to_dict()


def test_parse_accepts_bare_yaml_document(raw_doc):
    ui = parse_ui_document(raw_doc)
    assert ui.execution == {k: v for k, v in raw_doc.items() if k != "layout"}
    assert ui.layout.nodes["planner"].x == 560.0


def test_parse_rejects_unknown_top_level_keys(ui_doc):
    payload = ui_doc.to_dict()
    payload["surprise"] = True
    with pytest.raises(UiContractError):
        parse_ui_document(payload)


def test_parse_rejects_unknown_execution_keys(ui_doc):
    payload = ui_doc.to_dict()
    payload["execution"]["layout"] = {}
    with pytest.raises(UiContractError):
        parse_ui_document(payload)


def test_parse_rejects_unsupported_ui_schema_version(ui_doc):
    payload = ui_doc.to_dict()
    payload["ui_schema_version"] = 99
    with pytest.raises(UiContractError):
        parse_ui_document(payload)


def test_parse_rejects_non_mapping():
    with pytest.raises(UiContractError):
        parse_ui_document("nope")


def test_parse_drops_stale_layout_entries(ui_doc):
    payload = ui_doc.to_dict()
    payload["layout"]["nodes"]["ghost"] = {"x": 1, "y": 2}
    payload["layout"]["edges"].append({"from": "ghost", "to": "planner", "style": "solid"})
    reparsed = parse_ui_document(payload)
    assert "ghost" not in reparsed.layout.nodes
    assert all(e.source != "ghost" for e in reparsed.layout.edges)


def test_ui_document_from_dag(raw_doc):
    dag = load_dag(SAMPLE_PIPELINE, registry=default_predicate_registry(), allow_cycles=True)
    ui = ui_document_from_dag(dag)
    assert isinstance(ui, UiDocument)
    assert ui.execution["entrypoint"] == dag.entrypoint
    assert set(ui.layout.nodes) == set(dag.node_ids())


def test_ui_document_from_dag_accepts_layout(raw_doc):
    dag = load_dag(SAMPLE_PIPELINE, registry=default_predicate_registry(), allow_cycles=True)
    layout = Layout(nodes={"planner": NodeLayout(x=1.0, y=2.0)})
    ui = ui_document_from_dag(dag, layout)
    assert ui.layout.nodes["planner"].x == 1.0
    assert set(ui.layout.nodes) == set(dag.node_ids())


def test_ui_document_from_dag_rejects_non_dag():
    with pytest.raises(UiContractError):
        ui_document_from_dag({"not": "a dag"})


def test_ui_document_to_yaml_doc_rejects_non_document():
    with pytest.raises(UiContractError):
        ui_document_to_yaml_doc({"not": "a ui document"})
