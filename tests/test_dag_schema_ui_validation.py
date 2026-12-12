"""Tests for the backend validation rules of the frontend save format."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from dag_schema import (
    UiValidationError,
    UiValidationResult,
    build_ui_document,
    default_predicate_registry,
    UiContractError,
    load_ui_document,
    orchestrator_custom_nodes,
    parse_ui_document,
    read_yaml,
    ui_document_to_yaml_doc,
    validate_ui_document,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_PIPELINE = REPO_ROOT / "pipelines" / "orchestrator.yaml"


@pytest.fixture
def raw_doc():
    return read_yaml(SAMPLE_PIPELINE)


@pytest.fixture
def payload(raw_doc):
    return build_ui_document(raw_doc).to_dict()


def _validate(payload, **kwargs):
    kwargs.setdefault("registry", default_predicate_registry())
    kwargs.setdefault("custom_nodes", orchestrator_custom_nodes())
    kwargs.setdefault("allow_cycles", True)
    return validate_ui_document(payload, **kwargs)


def _paths(result):
    return {issue.path for issue in result.issues}


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------
def test_sample_pipeline_is_valid(payload):
    result = _validate(payload)
    assert result.ok, result.format()
    assert result.document is not None
    assert result.document.execution["entrypoint"] == "groomer"


def test_result_is_json_serializable(payload):
    result = _validate(payload)
    assert json.loads(json.dumps(result.to_dict()))["ok"] is True


def test_load_ui_document_returns_document(payload):
    ui = load_ui_document(
        payload,
        registry=default_predicate_registry(),
        custom_nodes=orchestrator_custom_nodes(),
        allow_cycles=True,
    )
    assert ui.layout.nodes["planner"].x == 560.0


def test_load_ui_document_raises_on_errors(payload):
    payload["execution"]["nodes"][0]["verb"] = "teleport"
    with pytest.raises(UiValidationError) as excinfo:
        load_ui_document(
            payload,
            registry=default_predicate_registry(),
            custom_nodes=orchestrator_custom_nodes(),
            allow_cycles=True,
        )
    assert "teleport" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Envelope rules
# ---------------------------------------------------------------------------
def test_non_mapping_payload_is_rejected():
    result = _validate(["nope"])
    assert not result.ok
    assert "$" in _paths(result)


def test_unknown_top_level_key_is_rejected(payload):
    payload["extra"] = 1
    result = _validate(payload)
    assert not result.ok
    assert any("unknown top-level UI keys" in i.message for i in result.errors)


def test_layout_inside_execution_is_rejected(payload):
    payload["execution"]["layout"] = {"nodes": {}}
    result = _validate(payload)
    assert not result.ok
    assert any("layout" in i.message for i in result.errors)


def test_layout_inside_execution_is_rejected_by_parser(payload):
    payload["execution"]["layout"] = {"nodes": {}}
    with pytest.raises(UiContractError):
        parse_ui_document(payload)


def test_empty_execution_is_rejected(payload):
    payload["execution"] = {}
    result = _validate(payload)
    assert not result.ok
    assert "$.execution" in _paths(result)


# ---------------------------------------------------------------------------
# Execution rules (delegated to the DAG validator)
# ---------------------------------------------------------------------------
def test_unknown_verb_is_rejected(payload):
    payload["execution"]["nodes"][1]["verb"] = "teleport"
    result = _validate(payload)
    assert not result.ok
    assert any("teleport" in i.message for i in result.errors)


def test_unknown_edge_target_is_rejected(payload):
    payload["execution"]["edges"][0]["to"] = "ghost"
    result = _validate(payload)
    assert not result.ok
    assert any("ghost" in i.message for i in result.errors)


def test_unknown_condition_is_rejected(payload):
    payload["execution"]["conditionals"][0]["condition"] = "no_such_predicate"
    result = _validate(payload)
    assert not result.ok
    assert any("no_such_predicate" in i.message for i in result.errors)


def test_unknown_custom_node_is_rejected(payload):
    payload["execution"]["nodes"][0]["custom"] = "ghost_node"
    result = _validate(payload)
    assert not result.ok
    assert any("ghost_node" in i.message for i in result.errors)


def test_missing_required_verb_arg_is_rejected(payload):
    node = next(n for n in payload["execution"]["nodes"] if n["id"] == "memory_agent")
    node["args"].pop("role")
    result = _validate(payload)
    assert not result.ok
    assert any("role" in i.message for i in result.errors)


def test_execution_issue_paths_are_prefixed(payload):
    payload["execution"]["edges"][0]["to"] = "ghost"
    result = _validate(payload)
    assert all(issue.path.startswith("$.execution") for issue in result.errors)


def test_cycles_are_rejected_without_allow_cycles(payload):
    # The sample pipeline opts in via graph.metadata.allow_cycles, so cycles
    # are only warnings there; removing the opt-in makes them hard errors.
    payload["execution"]["graph"]["metadata"].pop("allow_cycles")
    result = _validate(payload, allow_cycles=False)
    assert not result.ok
    assert any("cycle" in i.message for i in result.errors)


def test_cycles_are_warnings_when_pipeline_opts_in(payload):
    result = _validate(payload, allow_cycles=False)
    assert result.ok
    assert any("cycle" in i.message for i in result.warnings)


# ---------------------------------------------------------------------------
# Layout rules
# ---------------------------------------------------------------------------
def test_non_numeric_coordinate_is_rejected(payload):
    payload["layout"]["nodes"]["groomer"]["x"] = "left"
    result = _validate(payload)
    assert not result.ok
    assert "$.layout.nodes.groomer.x" in _paths(result)


def test_non_finite_coordinate_is_rejected(payload):
    payload["layout"]["nodes"]["groomer"]["y"] = float("inf")
    result = _validate(payload)
    assert not result.ok
    assert "$.layout.nodes.groomer.y" in _paths(result)


def test_non_positive_size_is_rejected(payload):
    payload["layout"]["nodes"]["groomer"]["width"] = 0
    result = _validate(payload)
    assert not result.ok
    assert "$.layout.nodes.groomer.width" in _paths(result)


def test_unknown_group_reference_is_rejected(payload):
    payload["layout"]["nodes"]["planner"]["group"] = "nope"
    result = _validate(payload)
    assert not result.ok
    assert "$.layout.nodes.planner.group" in _paths(result)


def test_unknown_group_parent_is_rejected(payload):
    payload["layout"]["groups"]["grooming"]["parent"] = "nope"
    result = _validate(payload)
    assert not result.ok
    assert "$.layout.groups.grooming" in _paths(result)


def test_group_parent_cycle_is_rejected(payload):
    payload["layout"]["groups"]["grooming"]["parent"] = "execution"
    payload["layout"]["groups"]["execution"]["parent"] = "grooming"
    result = _validate(payload)
    assert not result.ok
    assert any("cycle" in i.message for i in result.errors)


def test_unknown_edge_style_is_rejected(payload):
    payload["layout"]["edges"][0]["style"] = "wavy"
    result = _validate(payload)
    assert not result.ok
    assert "$.layout.edges[0].style" in _paths(result)


def test_unknown_label_position_is_rejected(payload):
    payload["layout"]["edges"][0]["label_position"] = "top"
    result = _validate(payload)
    assert not result.ok
    assert "$.layout.edges[0].label_position" in _paths(result)


def test_non_positive_edge_width_is_rejected(payload):
    payload["layout"]["edges"][0]["width"] = -1
    result = _validate(payload)
    assert not result.ok
    assert "$.layout.edges[0].width" in _paths(result)


def test_malformed_waypoint_is_rejected(payload):
    payload["layout"]["edges"][0]["waypoints"] = [[1, 2], [3]]
    result = _validate(payload)
    assert not result.ok
    assert "$.layout.edges[0].waypoints[1]" in _paths(result)


def test_edge_layout_without_endpoints_is_rejected(payload):
    payload["layout"]["edges"].append({"style": "solid"})
    result = _validate(payload)
    assert not result.ok
    assert any("requires 'from' and 'to'" in i.message for i in result.errors)


def test_non_positive_zoom_is_rejected(payload):
    payload["layout"]["viewport"]["zoom"] = 0
    result = _validate(payload)
    assert not result.ok
    assert "$.layout.viewport.zoom" in _paths(result)


def test_layout_must_be_a_mapping(payload):
    payload["layout"] = ["nope"]
    result = _validate(payload)
    assert not result.ok
    assert "$.layout" in _paths(result)


# ---------------------------------------------------------------------------
# Warnings (non-fatal)
# ---------------------------------------------------------------------------
def test_stale_node_layout_is_a_warning(payload):
    payload["layout"]["nodes"]["ghost"] = {"x": 1, "y": 2}
    result = _validate(payload)
    assert result.ok
    assert any("ghost" in i.message for i in result.warnings)


def test_missing_node_layout_is_a_warning(payload):
    del payload["layout"]["nodes"]["planner"]
    result = _validate(payload)
    assert result.ok
    assert any("planner" in i.message for i in result.warnings)


def test_duplicate_edge_layout_is_a_warning(payload):
    payload["layout"]["edges"].append(copy.deepcopy(payload["layout"]["edges"][0]))
    result = _validate(payload)
    assert result.ok
    assert any("duplicate edge layout" in i.message for i in result.warnings)


def test_stale_edge_layout_is_a_warning(payload):
    payload["layout"]["edges"].append({"from": "ghost", "to": "planner", "style": "solid"})
    result = _validate(payload)
    assert result.ok
    assert any("ghost" in i.message for i in result.warnings)


# ---------------------------------------------------------------------------
# Save -> reload
# ---------------------------------------------------------------------------
def test_validated_document_saves_back_to_yaml(payload):
    result = _validate(payload)
    assert result.ok
    yaml_doc = ui_document_to_yaml_doc(result.document)
    assert yaml_doc["entrypoint"] == "groomer"
    assert "layout" in yaml_doc
    # The saved document must itself be a valid DAG document.
    from dag_schema import build_dag

    dag = build_dag(
        yaml_doc,
        registry=default_predicate_registry(),
        custom_nodes=orchestrator_custom_nodes(),
        allow_cycles=True,
    )
    assert dag.node_ids() == (
        "groomer",
        "human_review",
        "planner",
        "code_writer",
        "memory_agent",
        "reviewer",
    )


def test_result_format_is_human_readable(payload):
    payload["layout"]["edges"][0]["style"] = "wavy"
    result = _validate(payload)
    text = result.format()
    assert "[error]" in text
    assert "wavy" in text


def test_empty_result_format():
    assert UiValidationResult().format() == "UI document is valid."
