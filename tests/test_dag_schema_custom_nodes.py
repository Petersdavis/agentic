"""Tests for custom node registration (``dag_schema.custom_nodes``)."""

from __future__ import annotations

import pytest

from dag_schema.contract import ContractError, ExecutionContract, NodeResult, build_default_contract
from dag_schema.custom_nodes import (
    LEGACY_NODE_REPLACEMENTS,
    ORCHESTRATOR_CUSTOM_NODES,
    custom_node_rationale,
    legacy_node_replacements,
    load_callable,
    orchestrator_custom_nodes,
    register_custom_node,
)
from dag_schema.types import Node
from dag_schema.verbs import CustomNodeSpec


def test_orchestrator_custom_nodes_are_only_the_special_purpose_two():
    """Only genuinely special-purpose nodes stay custom."""
    specs = orchestrator_custom_nodes()
    assert set(specs) == {"groomer", "planner"}
    for name, spec in specs.items():
        assert spec.name == name
        assert spec.callable_path
        assert spec.description


def test_memory_agent_is_no_longer_a_custom_node():
    """The memory curator is now the generic ``llm_prompt`` verb."""
    assert "memory_agent" not in orchestrator_custom_nodes()
    assert legacy_node_replacements()["memory_agent"] == "llm_prompt"


def test_legacy_node_replacements_cover_generic_migrations():
    replacements = legacy_node_replacements()
    assert replacements == {
        "human_review": "human_review",
        "code_writer": "workspace_edit",
        "reviewer": "review",
        "memory_agent": "llm_prompt",
    }
    # The mapping is a copy, not the module-level dict.
    replacements.pop("reviewer")
    assert "reviewer" in LEGACY_NODE_REPLACEMENTS


def test_orchestrator_custom_nodes_returns_copy():
    specs = orchestrator_custom_nodes()
    specs.pop("groomer")
    assert "groomer" in ORCHESTRATOR_CUSTOM_NODES


def test_custom_node_rationale_covers_all_custom_nodes():
    rationale = custom_node_rationale()
    assert set(rationale) == set(orchestrator_custom_nodes())
    for reason in rationale.values():
        assert reason.strip()


def test_load_callable_resolves_dotted_path():
    fn = load_callable("dag_schema.custom_nodes:orchestrator_custom_nodes")
    assert callable(fn)
    assert fn() is not None


def test_load_callable_rejects_bad_path():
    with pytest.raises(ContractError):
        load_callable("")
    with pytest.raises(ContractError):
        load_callable("no_such_module_xyz:fn")
    with pytest.raises(ContractError):
        load_callable("dag_schema.custom_nodes:does_not_exist")


def test_register_custom_node_with_handler():
    contract = ExecutionContract()
    spec = CustomNodeSpec(name="echo", callable_path="", outputs=("echoed",))
    register_custom_node(contract, spec, handler=lambda inv: NodeResult(update={"echoed": 1}))
    resolved = contract.contract_for(Node(id="e", custom="echo"))
    assert resolved.outputs == ("echoed",)
    result = contract.execute(Node(id="e", custom="echo"), {})
    assert result.update == {"echoed": 1}


def test_register_custom_node_rejects_non_contract():
    with pytest.raises(ContractError):
        register_custom_node(object(), CustomNodeSpec(name="x", callable_path=""))


def test_build_default_contract_includes_orchestrator_custom_nodes():
    contract = build_default_contract()
    assert set(contract.custom_nodes) == {"groomer", "planner"}


def test_custom_node_contracts_resolve_for_orchestrator_pipeline():
    from dag_schema import default_predicate_registry, load_dag

    contract = build_default_contract()
    dag = load_dag(
        "pipelines/orchestrator.yaml",
        registry=default_predicate_registry(),
        custom_nodes=contract.custom_nodes,
        allow_cycles=True,
    )
    contracts = {c.node_id: c for c in contract.contracts_for(dag)}
    assert contracts["groomer"].kind == "custom"
    assert contracts["planner"].kind == "custom"
    # Everything else is a generic verb.
    assert contracts["code_writer"].kind == "generic"
    assert contracts["code_writer"].verb == "workspace_edit"
    assert contracts["reviewer"].kind == "generic"
    assert contracts["reviewer"].verb == "review"
    assert contracts["memory_agent"].kind == "generic"
    assert contracts["memory_agent"].verb == "llm_prompt"
    assert contracts["human_review"].kind == "generic"
    assert contracts["human_review"].verb == "human_review"
    # Every node resolves to a handler.
    assert all(c.handler is not None for c in contracts.values())
