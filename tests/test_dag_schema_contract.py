"""Tests for the node model and execution contract (``dag_schema.contract``)."""

from __future__ import annotations

import pytest

from dag_schema.contract import (
    ContractError,
    ExecutionContract,
    NodeContract,
    NodeExecutionError,
    NodeInvocation,
    NodeResult,
    VerbHandlerRegistry,
    build_default_contract,
)
from dag_schema.types import ContextInjection, Node
from dag_schema.verbs import CustomNodeSpec, list_verbs


# ---------------------------------------------------------------------------
# NodeResult / NodeInvocation
# ---------------------------------------------------------------------------
def test_node_result_defaults():
    result = NodeResult()
    assert result.update == {}
    assert result.route is None
    assert result.logs == ()
    assert result.to_dict() == {"update": {}, "route": None, "logs": []}


def test_node_invocation_accessors():
    inv = NodeInvocation(
        node_id="n",
        verb="route",
        args={"a": 1},
        state={"k": "v"},
        context=None,  # type: ignore[arg-type]
        services={"svc": 42},
    )
    assert inv.arg("a") == 1
    assert inv.arg("missing", "d") == "d"
    assert inv.state_value("k") == "v"
    assert inv.service("svc") == 42
    assert inv.service("nope", "d") == "d"


# ---------------------------------------------------------------------------
# VerbHandlerRegistry
# ---------------------------------------------------------------------------
def test_verb_registry_register_and_get():
    reg = VerbHandlerRegistry()
    handler = lambda inv: NodeResult()  # noqa: E731
    reg.register("route", handler)
    assert reg.has("route")
    assert reg.get("route") is handler
    assert "route" in reg.verbs()


def test_verb_registry_rejects_unknown_verb():
    reg = VerbHandlerRegistry()
    with pytest.raises(ContractError):
        reg.register("teleport", lambda inv: NodeResult())


def test_verb_registry_get_missing_raises():
    reg = VerbHandlerRegistry()
    with pytest.raises(ContractError):
        reg.get("route")


def test_verb_registry_missing_verbs():
    reg = VerbHandlerRegistry()
    reg.register("route", lambda inv: NodeResult())
    missing = reg.missing_verbs()
    assert "route" not in missing
    assert set(missing) == set(list_verbs()) - {"route"}


# ---------------------------------------------------------------------------
# NodeContract.validate
# ---------------------------------------------------------------------------
def test_contract_validate_ok():
    contract = NodeContract(
        node_id="n",
        kind="generic",
        verb="llm_prompt",
        args={"role": "coder"},
        handler=lambda inv: NodeResult(),
    )
    assert contract.validate() == ()


def test_contract_validate_missing_handler():
    contract = NodeContract(node_id="n", kind="generic", verb="route")
    assert any("no handler" in p for p in contract.validate())


def test_contract_validate_missing_required_arg():
    contract = NodeContract(
        node_id="n",
        kind="generic",
        verb="llm_prompt",
        args={},
        handler=lambda inv: NodeResult(),
    )
    assert any("requires arg 'role'" in p for p in contract.validate())


def test_contract_validate_unknown_arg():
    contract = NodeContract(
        node_id="n",
        kind="generic",
        verb="review",
        args={"bogus": 1},
        handler=lambda inv: NodeResult(),
    )
    assert any("does not accept arg 'bogus'" in p for p in contract.validate())


def test_contract_validate_unknown_verb():
    contract = NodeContract(
        node_id="n",
        kind="generic",
        verb="teleport",
        handler=lambda inv: NodeResult(),
    )
    assert any("unknown verb" in p for p in contract.validate())


def test_contract_validate_custom_without_name():
    contract = NodeContract(
        node_id="n",
        kind="custom",
        handler=lambda inv: NodeResult(),
    )
    assert any("declares no name" in p for p in contract.validate())


# ---------------------------------------------------------------------------
# ExecutionContract resolution
# ---------------------------------------------------------------------------
def test_contract_for_generic_node():
    contract = build_default_contract()
    node = Node(id="r", verb="route")
    resolved = contract.contract_for(node)
    assert resolved.kind == "generic"
    assert resolved.verb == "route"
    assert resolved.handler is not None
    assert resolved.inputs == ()
    assert resolved.outputs == ()


def test_contract_for_unknown_verb_raises():
    contract = build_default_contract()
    with pytest.raises(ContractError):
        contract.contract_for(Node(id="x", verb="teleport"))


def test_contract_for_unknown_custom_raises():
    contract = build_default_contract(custom_nodes={})
    with pytest.raises(ContractError):
        contract.contract_for(Node(id="x", custom="nope"))


def test_contract_for_custom_node_with_handler():
    contract = ExecutionContract()
    spec = CustomNodeSpec(
        name="my_node",
        callable_path="",
        inputs=("a",),
        outputs=("b",),
    )
    contract.register_custom_node(spec, handler=lambda inv: NodeResult(update={"b": 1}))
    resolved = contract.contract_for(Node(id="n", custom="my_node"))
    assert resolved.kind == "custom"
    assert resolved.custom == "my_node"
    assert resolved.inputs == ("a",)
    assert resolved.outputs == ("b",)


def test_contract_for_custom_node_without_handler_or_path_raises():
    contract = ExecutionContract()
    contract.register_custom_node(CustomNodeSpec(name="my_node", callable_path=""))
    with pytest.raises(ContractError):
        contract.contract_for(Node(id="n", custom="my_node"))


def test_register_custom_handler_requires_declared_node():
    contract = ExecutionContract()
    with pytest.raises(ContractError):
        contract.register_custom_handler("ghost", lambda inv: NodeResult())


def test_contract_context_roles_captured():
    contract = build_default_contract()
    node = Node(
        id="n",
        verb="route",
        context=(
            ContextInjection(text="a", role="system_prompt"),
            ContextInjection(text="b", role="memory"),
        ),
    )
    resolved = contract.contract_for(node)
    assert resolved.context_roles == ("system_prompt", "memory")


# ---------------------------------------------------------------------------
# ExecutionContract.execute
# ---------------------------------------------------------------------------
def test_execute_route_node():
    contract = build_default_contract()
    result = contract.execute(Node(id="r", verb="route"), {})
    assert isinstance(result, NodeResult)
    assert result.update == {}


def test_execute_passes_resolved_context_to_handler():
    captured = {}

    def handler(inv: NodeInvocation) -> NodeResult:
        captured["context"] = inv.context
        captured["args"] = dict(inv.args)
        return NodeResult(update={"ok": True})

    contract = ExecutionContract()
    contract.verb_handlers.register("memory_lookup", handler)
    node = Node(
        id="n",
        verb="memory_lookup",
        args={"top_k": 3},
        context=(ContextInjection(text="hello", role="context"),),
    )
    result = contract.execute(node, {})
    assert result.update == {"ok": True}
    assert captured["args"] == {"top_k": 3}
    assert captured["context"].entries[0].value == "hello"


def test_execute_merges_services():
    seen = {}

    def handler(inv: NodeInvocation) -> NodeResult:
        seen["base"] = inv.service("base")
        seen["override"] = inv.service("override")
        return NodeResult()

    contract = ExecutionContract(services={"base": 1, "override": 1})
    contract.verb_handlers.register("route", handler)
    contract.execute(Node(id="n", verb="route"), {}, services={"override": 2})
    assert seen == {"base": 1, "override": 2}


def test_execute_wraps_handler_errors():
    def boom(inv: NodeInvocation) -> NodeResult:
        raise RuntimeError("kaboom")

    contract = ExecutionContract()
    contract.verb_handlers.register("route", boom)
    with pytest.raises(NodeExecutionError) as exc:
        contract.execute(Node(id="n", verb="route"), {})
    assert "kaboom" in str(exc.value)


def test_execute_coerces_mapping_return():
    contract = ExecutionContract()
    contract.verb_handlers.register("route", lambda inv: {"a": 1})
    result = contract.execute(Node(id="n", verb="route"), {})
    assert result.update == {"a": 1}


def test_execute_rejects_bad_return_type():
    contract = ExecutionContract()
    contract.verb_handlers.register("route", lambda inv: 42)
    with pytest.raises(NodeExecutionError):
        contract.execute(Node(id="n", verb="route"), {})


def test_as_node_function_appends_logs():
    contract = ExecutionContract()
    contract.verb_handlers.register(
        "route", lambda inv: NodeResult(update={"x": 1}, logs=("line",))
    )
    fn = contract.as_node_function(Node(id="n", verb="route"))
    update = fn({"logs": ["existing"]})
    assert update["x"] == 1
    assert update["logs"] == ["existing", "line"]


def test_validate_dag_reports_problems():
    from dag_schema.types import Dag, GraphMetadata

    contract = build_default_contract(custom_nodes={})
    dag = Dag(
        schema_version=1,
        graph=GraphMetadata(id="g"),
        entrypoint="a",
        nodes=(Node(id="a", verb="route"), Node(id="b", custom="ghost")),
    )
    problems = contract.validate_dag(dag)
    assert len(problems) == 1
    assert "ghost" in problems[0]


def test_build_default_contract_has_all_verb_handlers():
    contract = build_default_contract()
    assert contract.verb_handlers.missing_verbs() == ()
    assert set(contract.verb_handlers.verbs()) == set(list_verbs())
