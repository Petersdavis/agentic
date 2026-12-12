"""Tests for the built-in verb catalogue and custom node contract."""

from __future__ import annotations

import pytest

from dag_schema.verbs import (
    CustomNodeSpec,
    ENTRYPOINT_SAFE_VERBS,
    get_verb_spec,
    is_supported_verb,
    list_verbs,
    validate_verb_args,
    verb_catalogue,
)

#: The verbs the task explicitly requires the schema to support.
REQUIRED_VERBS = (
    "llm_prompt",
    "memory_lookup",
    "sql_query",
    "workspace_edit",
    "review",
    "route",
)


def test_required_verbs_are_supported():
    supported = set(list_verbs())
    for verb in REQUIRED_VERBS:
        assert verb in supported, f"missing required verb {verb!r}"


def test_list_verbs_is_sorted_and_unique():
    verbs = list_verbs()
    assert list(verbs) == sorted(verbs)
    assert len(verbs) == len(set(verbs))


def test_is_supported_verb():
    assert is_supported_verb("llm_prompt")
    assert not is_supported_verb("teleport")
    assert not is_supported_verb(None)
    assert not is_supported_verb(42)


def test_get_verb_spec_contract():
    spec = get_verb_spec("llm_prompt")
    assert spec.name == "llm_prompt"
    assert "role" in spec.required_args
    assert "prompt_template" in spec.optional_args
    assert spec.inputs and spec.outputs
    assert spec.to_dict()["name"] == "llm_prompt"


def test_get_verb_spec_unknown_raises():
    with pytest.raises(KeyError):
        get_verb_spec("does_not_exist")


def test_validate_verb_args_accepts_valid_args():
    assert validate_verb_args("llm_prompt", {"role": "coder"}) == ()
    assert validate_verb_args("memory_lookup", {"top_k": 3}) == ()
    assert validate_verb_args("route", {}) == ()


def test_validate_verb_args_rejects_missing_required():
    problems = validate_verb_args("llm_prompt", {})
    assert any("requires arg 'role'" in p for p in problems)


def test_validate_verb_args_rejects_unknown_arg():
    problems = validate_verb_args("review", {"bogus": 1})
    assert any("does not accept arg 'bogus'" in p for p in problems)


def test_validate_verb_args_rejects_unknown_verb():
    problems = validate_verb_args("nope", {})
    assert problems and "Unknown verb" in problems[0]


def test_verb_catalogue_covers_all_verbs():
    catalogue = verb_catalogue()
    assert set(catalogue) == set(list_verbs())
    for name, entry in catalogue.items():
        assert entry["description"]
        assert isinstance(entry["required_args"], list)


def test_entrypoint_safe_verbs_cover_catalogue():
    assert set(ENTRYPOINT_SAFE_VERBS) == set(list_verbs())


def test_custom_node_spec_roundtrip():
    spec = CustomNodeSpec(
        name="groomer",
        callable_path="nodes.groomer:groomer_node_exec",
        description="Backlog groomer",
        inputs=("tasks",),
        outputs=("grooming_report",),
    )
    payload = spec.to_dict()
    assert payload["name"] == "groomer"
    assert payload["callable_path"] == "nodes.groomer:groomer_node_exec"
    assert payload["inputs"] == ["tasks"]
