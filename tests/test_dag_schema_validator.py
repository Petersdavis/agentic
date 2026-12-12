"""Tests for structural validation of raw YAML DAG documents."""

from __future__ import annotations

import copy
import pytest

from dag_schema.validator import (
    DagValidationError,
    ValidationResult,
    find_cycles,
    validate_dag_document,
)


def _messages(result: ValidationResult) -> str:
    return "\n".join(str(i) for i in result.issues)


def test_minimal_document_is_valid(minimal_doc, registry):
    result = validate_dag_document(minimal_doc, registry=registry)
    assert result.ok, _messages(result)


def test_root_must_be_mapping(registry):
    result = validate_dag_document(["not", "a", "mapping"], registry=registry)
    assert not result.ok
    assert "expected a mapping" in _messages(result)


def test_missing_required_top_level_keys(registry):
    result = validate_dag_document({}, registry=registry)
    text = _messages(result)
    for key in ("schema_version", "graph", "entrypoint", "nodes"):
        assert key in text


def test_unknown_top_level_key_rejected(minimal_doc, registry):
    doc = copy.deepcopy(minimal_doc)
    doc["surprise"] = True
    result = validate_dag_document(doc, registry=registry)
    assert not result.ok
    assert "unknown key 'surprise'" in _messages(result)


def test_unsupported_schema_version(minimal_doc, registry):
    doc = copy.deepcopy(minimal_doc)
    doc["schema_version"] = 99
    result = validate_dag_document(doc, registry=registry)
    assert not result.ok
    assert "unsupported schema version 99" in _messages(result)


def test_schema_version_must_be_int(minimal_doc, registry):
    doc = copy.deepcopy(minimal_doc)
    doc["schema_version"] = "1"
    result = validate_dag_document(doc, registry=registry)
    assert not result.ok
    assert "expected an integer" in _messages(result)


def test_duplicate_node_ids(minimal_doc, registry):
    doc = copy.deepcopy(minimal_doc)
    doc["nodes"].append({"id": "start_node", "verb": "route"})
    result = validate_dag_document(doc, registry=registry)
    assert not result.ok
    assert "duplicate node id 'start_node'" in _messages(result)


def test_reserved_node_id(minimal_doc, registry):
    doc = copy.deepcopy(minimal_doc)
    doc["nodes"].append({"id": "__end__", "verb": "route"})
    result = validate_dag_document(doc, registry=registry)
    assert not result.ok
    assert "reserved" in _messages(result)


def test_node_requires_verb_or_custom(minimal_doc, registry):
    doc = copy.deepcopy(minimal_doc)
    doc["nodes"].append({"id": "orphan"})
    result = validate_dag_document(doc, registry=registry)
    assert not result.ok
    assert "either 'verb' or 'custom'" in _messages(result)


def test_node_cannot_have_both_verb_and_custom(minimal_doc, registry):
    doc = copy.deepcopy(minimal_doc)
    doc["nodes"].append({"id": "both", "verb": "route", "custom": "groomer"})
    result = validate_dag_document(doc, registry=registry)
    assert not result.ok
    assert "only one of 'verb' or 'custom'" in _messages(result)


def test_unknown_verb_rejected(minimal_doc, registry):
    doc = copy.deepcopy(minimal_doc)
    doc["nodes"].append({"id": "weird", "verb": "teleport"})
    result = validate_dag_document(doc, registry=registry)
    assert not result.ok
    assert "unknown verb 'teleport'" in _messages(result)


def test_verb_args_validated(minimal_doc, registry):
    doc = copy.deepcopy(minimal_doc)
    doc["nodes"].append({"id": "prompt", "verb": "llm_prompt", "args": {"bogus": 1}})
    result = validate_dag_document(doc, registry=registry)
    assert not result.ok
    text = _messages(result)
    assert "requires arg 'role'" in text
    assert "does not accept arg 'bogus'" in text


def test_unknown_custom_node_rejected(minimal_doc, registry, custom_nodes):
    doc = copy.deepcopy(minimal_doc)
    doc["nodes"].append({"id": "mystery", "custom": "not_registered"})
    result = validate_dag_document(doc, registry=registry, custom_nodes=custom_nodes)
    assert not result.ok
    assert "unknown custom node 'not_registered'" in _messages(result)


def test_known_custom_node_accepted(minimal_doc, registry, custom_nodes):
    doc = copy.deepcopy(minimal_doc)
    doc["nodes"].append({"id": "groom", "custom": "groomer"})
    result = validate_dag_document(doc, registry=registry, custom_nodes=custom_nodes)
    assert result.ok, _messages(result)


def test_edge_targets_must_exist(minimal_doc, registry):
    doc = copy.deepcopy(minimal_doc)
    doc["edges"].append({"from": "start_node", "to": "ghost"})
    result = validate_dag_document(doc, registry=registry)
    assert not result.ok
    assert "unknown target node 'ghost'" in _messages(result)


def test_edge_source_must_exist(minimal_doc, registry):
    doc = copy.deepcopy(minimal_doc)
    doc["edges"].append({"from": "ghost", "to": "finish_node"})
    result = validate_dag_document(doc, registry=registry)
    assert not result.ok
    assert "unknown source node 'ghost'" in _messages(result)


def test_edge_to_end_marker_allowed(minimal_doc, registry):
    doc = copy.deepcopy(minimal_doc)
    doc["edges"].append({"from": "finish_node", "to": "END"})
    result = validate_dag_document(doc, registry=registry)
    assert result.ok, _messages(result)


def test_entrypoint_must_exist(minimal_doc, registry):
    doc = copy.deepcopy(minimal_doc)
    doc["entrypoint"] = "nowhere"
    result = validate_dag_document(doc, registry=registry)
    assert not result.ok
    assert "unknown entrypoint node 'nowhere'" in _messages(result)


def test_terminal_state_must_exist(minimal_doc, registry):
    doc = copy.deepcopy(minimal_doc)
    doc["terminal_states"] = ["ghost"]
    result = validate_dag_document(doc, registry=registry)
    assert not result.ok
    assert "unknown terminal node 'ghost'" in _messages(result)


def test_conditional_unknown_condition(minimal_doc, registry):
    doc = copy.deepcopy(minimal_doc)
    doc["conditionals"] = [
        {"from": "start_node", "condition": "no_such_predicate", "routes": {"x": "finish_node"}}
    ]
    result = validate_dag_document(doc, registry=registry)
    assert not result.ok
    assert "Unknown predicate 'no_such_predicate'" in _messages(result)


def test_conditional_unknown_route_target(minimal_doc, registry):
    doc = copy.deepcopy(minimal_doc)
    doc["conditionals"] = [
        {"from": "start_node", "condition": "review_approved", "routes": {"approved": "ghost"}}
    ]
    result = validate_dag_document(doc, registry=registry)
    assert not result.ok
    assert "unknown target node 'ghost'" in _messages(result)


def test_conditional_requires_routes(minimal_doc, registry):
    doc = copy.deepcopy(minimal_doc)
    doc["conditionals"] = [{"from": "start_node", "condition": "review_approved"}]
    result = validate_dag_document(doc, registry=registry)
    assert not result.ok
    assert "required key is missing" in _messages(result)


def test_conditional_expression_validated(minimal_doc, registry):
    doc = copy.deepcopy(minimal_doc)
    doc["conditionals"] = [
        {"from": "start_node", "condition": "__import__('os')", "routes": {"true": "finish_node"}}
    ]
    result = validate_dag_document(doc, registry=registry)
    assert not result.ok
    assert "only '.get(...)' calls are allowed" in _messages(result)


def test_context_requires_exactly_one_source(minimal_doc, registry):
    doc = copy.deepcopy(minimal_doc)
    doc["nodes"][0]["context"] = [{"file": "a.md", "text": "b"}]
    result = validate_dag_document(doc, registry=registry)
    assert not result.ok
    assert "exactly one of 'file', 'text' or 'state_key'" in _messages(result)


def test_context_unknown_key(minimal_doc, registry):
    doc = copy.deepcopy(minimal_doc)
    doc["nodes"][0]["context"] = [{"file": "a.md", "bogus": 1}]
    result = validate_dag_document(doc, registry=registry)
    assert not result.ok
    assert "unknown key 'bogus'" in _messages(result)


def test_retry_validation(minimal_doc, registry):
    doc = copy.deepcopy(minimal_doc)
    doc["nodes"][0]["retry"] = {"max_attempts": 0, "bogus": 1}
    result = validate_dag_document(doc, registry=registry)
    assert not result.ok
    text = _messages(result)
    assert "expected an integer >= 1" in text
    assert "unknown key 'bogus'" in text


def test_timeout_validation(minimal_doc, registry):
    doc = copy.deepcopy(minimal_doc)
    doc["nodes"][0]["timeout"] = {"seconds": -5}
    result = validate_dag_document(doc, registry=registry)
    assert not result.ok
    assert "expected a positive number" in _messages(result)


def test_timeout_requires_seconds(minimal_doc, registry):
    doc = copy.deepcopy(minimal_doc)
    doc["nodes"][0]["timeout"] = {"on_timeout": "x"}
    result = validate_dag_document(doc, registry=registry)
    assert not result.ok
    assert "required key is missing" in _messages(result)


def test_cycle_is_rejected_by_default(minimal_doc, registry):
    doc = copy.deepcopy(minimal_doc)
    doc["edges"].append({"from": "finish_node", "to": "start_node"})
    result = validate_dag_document(doc, registry=registry)
    assert not result.ok
    assert "cycle" in _messages(result)


def test_cycle_allowed_when_opted_in(minimal_doc, registry):
    doc = copy.deepcopy(minimal_doc)
    doc["graph"]["metadata"] = {"allow_cycles": True}
    doc["edges"].append({"from": "finish_node", "to": "start_node"})
    result = validate_dag_document(doc, registry=registry)
    assert result.ok, _messages(result)
    assert result.warnings, "expected a cycle warning"


def test_allow_cycles_kwarg(minimal_doc, registry):
    doc = copy.deepcopy(minimal_doc)
    doc["edges"].append({"from": "finish_node", "to": "start_node"})
    result = validate_dag_document(doc, registry=registry, allow_cycles=True)
    assert result.ok, _messages(result)


def test_find_cycles_detects_loop(minimal_doc):
    doc = copy.deepcopy(minimal_doc)
    doc["edges"].append({"from": "finish_node", "to": "start_node"})
    cycles = find_cycles(doc)
    assert cycles
    assert set(cycles[0]) == {"start_node", "finish_node"}


def test_find_cycles_ignores_conditional_end_routes(minimal_doc):
    doc = copy.deepcopy(minimal_doc)
    doc["conditionals"] = [
        {"from": "finish_node", "condition": "review_approved", "routes": {"approved": "__end__"}}
    ]
    assert find_cycles(doc) == []


def test_layout_references_unknown_node(minimal_doc, registry):
    doc = copy.deepcopy(minimal_doc)
    doc["layout"] = {"nodes": {"ghost": {"x": 1, "y": 2}}}
    result = validate_dag_document(doc, registry=registry)
    assert not result.ok
    assert "layout references unknown node 'ghost'" in _messages(result)


def test_layout_unknown_key(minimal_doc, registry):
    doc = copy.deepcopy(minimal_doc)
    doc["layout"] = {"bogus": 1}
    result = validate_dag_document(doc, registry=registry)
    assert not result.ok
    assert "unknown key 'bogus'" in _messages(result)


def test_validation_result_formatting(minimal_doc, registry):
    doc = copy.deepcopy(minimal_doc)
    doc["entrypoint"] = "nowhere"
    result = validate_dag_document(doc, registry=registry)
    assert "Invalid" not in result.format()
    assert "$.entrypoint" in result.format()
    with pytest.raises(DagValidationError):
        raise DagValidationError(result)
