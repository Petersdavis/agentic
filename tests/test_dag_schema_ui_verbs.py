"""Tests for the minimal control-flow verb surface (``dag_schema.ui_verbs``).

The verb set is *derived* from the current orchestrator behaviour in
``.shared_orchestrator/main.py`` + ``graph.py``: advance, branch, pause, halt
and retry.  These tests pin that derivation against the real pipeline.
"""

from __future__ import annotations

import copy
from pathlib import Path

import pytest

from dag_schema import (
    CONTROL_VERBS,
    CONTROL_VERB_DESCRIPTIONS,
    PAUSE_VERBS,
    ControlVerbReport,
    build_ui_document,
    control_verb_catalogue,
    derive_control_verbs,
    is_control_verb,
    read_yaml,
    validate_control_verbs,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_PIPELINE = REPO_ROOT / "pipelines" / "orchestrator.yaml"


@pytest.fixture
def raw_doc():
    return read_yaml(SAMPLE_PIPELINE)


# ---------------------------------------------------------------------------
# Catalogue
# ---------------------------------------------------------------------------
def test_control_verb_set_is_minimal():
    assert CONTROL_VERBS == ("advance", "branch", "pause", "halt", "retry")


def test_every_verb_has_a_description():
    assert set(CONTROL_VERB_DESCRIPTIONS) == set(CONTROL_VERBS)


def test_catalogue_shape():
    catalogue = control_verb_catalogue()
    assert set(catalogue) == set(CONTROL_VERBS)
    for name, entry in catalogue.items():
        assert entry["name"] == name
        assert entry["description"]


@pytest.mark.parametrize("name", CONTROL_VERBS)
def test_is_control_verb(name):
    assert is_control_verb(name)


@pytest.mark.parametrize("name", ["llm_prompt", "route", "", None, 3])
def test_is_control_verb_rejects_others(name):
    assert not is_control_verb(name)


# ---------------------------------------------------------------------------
# Derivation against the real pipeline
# ---------------------------------------------------------------------------
def test_sample_pipeline_uses_all_five_verbs(raw_doc):
    report = derive_control_verbs(raw_doc)
    assert report.verbs() == tuple(sorted(CONTROL_VERBS))


def test_advance_locations(raw_doc):
    report = derive_control_verbs(raw_doc)
    assert report.locations("advance") == ("edges[0]", "edges[1]", "edges[2]")


def test_branch_locations(raw_doc):
    report = derive_control_verbs(raw_doc)
    assert report.locations("branch") == ("conditionals[0]", "conditionals[1]", "conditionals[2]")


def test_pause_locations(raw_doc):
    report = derive_control_verbs(raw_doc)
    locations = report.locations("pause")
    assert "nodes[human_review]" in locations
    assert "nodes[human_review].timeout" in locations


def test_halt_locations(raw_doc):
    report = derive_control_verbs(raw_doc)
    locations = report.locations("halt")
    assert "conditionals[1]" in locations  # planner -> __end__
    assert "conditionals[2]" in locations  # reviewer -> __end__


def test_retry_locations(raw_doc):
    report = derive_control_verbs(raw_doc)
    locations = report.locations("retry")
    assert "nodes[planner].retry" in locations
    assert "nodes[code_writer].retry" in locations
    assert "nodes[code_writer].retry.on_exhausted" in locations


def test_report_has_and_to_dict(raw_doc):
    report = derive_control_verbs(raw_doc)
    assert report.has("branch")
    assert not report.has("teleport")
    payload = report.to_dict()
    assert set(payload["verbs"]) == set(CONTROL_VERBS)
    assert payload["usages"]["branch"]["locations"] == [
        "conditionals[0]",
        "conditionals[1]",
        "conditionals[2]",
    ]


def test_report_locations_unknown_verb(raw_doc):
    report = derive_control_verbs(raw_doc)
    assert report.locations("teleport") == ()


def test_derive_accepts_execution_block(raw_doc):
    ui = build_ui_document(raw_doc)
    assert derive_control_verbs(ui.execution).verbs() == tuple(sorted(CONTROL_VERBS))


def test_derive_rejects_non_mapping():
    with pytest.raises(ValueError):
        derive_control_verbs(["nope"])


def test_minimal_pipeline_only_advances(minimal_doc):
    report = derive_control_verbs(minimal_doc)
    assert report.verbs() == ("advance",)


def test_empty_report():
    report = ControlVerbReport()
    assert report.verbs() == ()
    assert report.to_dict() == {"verbs": [], "usages": {}}


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------
def test_sample_pipeline_control_verbs_are_valid(raw_doc):
    assert validate_control_verbs(raw_doc) == ()


def test_edge_with_condition_is_rejected(raw_doc):
    doc = copy.deepcopy(raw_doc)
    doc["edges"][0]["condition"] = "groomer_approved"
    problems = validate_control_verbs(doc)
    assert any("advance" in p for p in problems)


def test_conditional_without_condition_is_rejected(raw_doc):
    doc = copy.deepcopy(raw_doc)
    doc["conditionals"][0].pop("condition")
    problems = validate_control_verbs(doc)
    assert any("requires a condition" in p for p in problems)


def test_conditional_without_routes_is_rejected(raw_doc):
    doc = copy.deepcopy(raw_doc)
    doc["conditionals"][0]["routes"] = {}
    problems = validate_control_verbs(doc)
    assert any("at least one route" in p for p in problems)


def test_retry_with_zero_attempts_is_rejected(raw_doc):
    doc = copy.deepcopy(raw_doc)
    node = next(n for n in doc["nodes"] if n["id"] == "planner")
    node["retry"]["max_attempts"] = 0
    problems = validate_control_verbs(doc)
    assert any("max_attempts" in p for p in problems)


def test_on_timeout_on_non_pause_node_is_rejected(raw_doc):
    doc = copy.deepcopy(raw_doc)
    node = next(n for n in doc["nodes"] if n["id"] == "reviewer")
    node["timeout"]["on_timeout"] = "blocked"
    problems = validate_control_verbs(doc)
    assert any("on_timeout" in p for p in problems)


def test_validate_rejects_non_mapping():
    problems = validate_control_verbs("nope")
    assert problems and "expected a mapping" in problems[0]


def test_pause_verbs_are_human_review():
    assert PAUSE_VERBS == ("human_review",)
