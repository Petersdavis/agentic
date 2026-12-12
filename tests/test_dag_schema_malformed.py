"""Malformed schema tests for the YAML DAG pipeline.

These tests exercise the *end-to-end* rejection path: a malformed YAML document
must fail at load time (``load_dag`` / ``build_dag``) with an actionable
:class:`dag_schema.DagValidationError`, and a malformed normalized :class:`Dag`
must fail at compile time with a :class:`dag_schema.CompilerError`.

They complement ``tests/test_dag_schema_validator.py`` (which unit-tests the
validator's individual checks) by asserting the *public* load/compile contract
that the migrated runtime depends on: bad input never reaches the graph.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from dag_schema import (
    END,
    CompilerError,
    DagLoadError,
    DagValidationError,
    build_dag,
    compile_dag,
    default_predicate_registry,
    load_dag,
    parse_yaml,
)
from dag_schema.types import (
    ConditionalTransition,
    Dag,
    Edge,
    GraphMetadata,
    Node,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _base_doc(**overrides):
    """A minimal valid document that individual tests mutate."""
    doc = {
        "schema_version": 1,
        "graph": {"id": "malformed"},
        "entrypoint": "start",
        "nodes": [
            {"id": "start", "verb": "route"},
            {"id": "finish", "verb": "route"},
        ],
        "edges": [{"from": "start", "to": "finish"}],
        "terminal_states": [END],
    }
    doc.update(overrides)
    return doc


def _load(doc):
    return build_dag(doc, registry=default_predicate_registry())


# ---------------------------------------------------------------------------
# Document-level malformation
# ---------------------------------------------------------------------------
def test_non_mapping_root_rejected(tmp_path):
    path = tmp_path / "pipeline.yaml"
    path.write_text("- just\n- a\n- list\n", encoding="utf-8")
    with pytest.raises(DagValidationError, match="mapping"):
        load_dag(path, registry=default_predicate_registry())


def test_invalid_yaml_syntax_rejected():
    with pytest.raises(DagLoadError, match="invalid YAML"):
        parse_yaml("nodes: [unclosed", source="<test>")


def test_missing_required_top_level_keys_rejected():
    with pytest.raises(DagValidationError) as excinfo:
        _load({"schema_version": 1, "graph": {"id": "x"}})
    message = str(excinfo.value)
    assert "entrypoint" in message
    assert "nodes" in message


def test_unknown_top_level_key_rejected():
    with pytest.raises(DagValidationError, match="unknown key"):
        _load(_base_doc(bogus_key=True))


def test_unsupported_schema_version_rejected():
    with pytest.raises(DagValidationError, match="unsupported schema version"):
        _load(_base_doc(schema_version=99))


def test_non_integer_schema_version_rejected():
    with pytest.raises(DagValidationError, match="expected an integer"):
        _load(_base_doc(schema_version="1"))


# ---------------------------------------------------------------------------
# Node-level malformation
# ---------------------------------------------------------------------------
def test_duplicate_node_ids_rejected():
    doc = _base_doc(
        nodes=[
            {"id": "start", "verb": "route"},
            {"id": "start", "verb": "route"},
        ],
        edges=[],
    )
    with pytest.raises(DagValidationError, match="duplicate node id"):
        _load(doc)


def test_node_without_verb_or_custom_rejected():
    doc = _base_doc(nodes=[{"id": "start"}], edges=[])
    with pytest.raises(DagValidationError, match="verb.*custom|custom.*verb"):
        _load(doc)


def test_node_with_both_verb_and_custom_rejected():
    doc = _base_doc(nodes=[{"id": "start", "verb": "route", "custom": "groomer"}], edges=[])
    with pytest.raises(DagValidationError, match="only one of"):
        _load(doc)


def test_unknown_verb_rejected():
    doc = _base_doc(nodes=[{"id": "start", "verb": "frobnicate"}], edges=[])
    with pytest.raises(DagValidationError, match="unknown verb"):
        _load(doc)


def test_verb_missing_required_arg_rejected():
    # ``llm_prompt`` requires ``role``.
    doc = _base_doc(nodes=[{"id": "start", "verb": "llm_prompt"}], edges=[])
    with pytest.raises(DagValidationError, match="requires arg 'role'"):
        _load(doc)


def test_verb_unknown_arg_rejected():
    doc = _base_doc(
        nodes=[{"id": "start", "verb": "route", "args": {"bogus": 1}}],
        edges=[],
    )
    with pytest.raises(DagValidationError, match="does not accept arg"):
        _load(doc)


def test_unknown_custom_node_rejected():
    # Custom node names are validated against the registered specs.
    from dag_schema.custom_nodes import orchestrator_custom_nodes

    doc = _base_doc(nodes=[{"id": "start", "custom": "ghost_node"}], edges=[])
    with pytest.raises(DagValidationError, match="unknown custom node"):
        build_dag(
            doc,
            registry=default_predicate_registry(),
            custom_nodes=orchestrator_custom_nodes(),
        )


def test_reserved_node_id_rejected():
    doc = _base_doc(nodes=[{"id": END, "verb": "route"}], edges=[])
    with pytest.raises(DagValidationError, match="reserved"):
        _load(doc)


# ---------------------------------------------------------------------------
# Edge / entrypoint / terminal malformation
# ---------------------------------------------------------------------------
def test_edge_to_unknown_target_rejected():
    doc = _base_doc(edges=[{"from": "start", "to": "ghost"}])
    with pytest.raises(DagValidationError, match="unknown target"):
        _load(doc)


def test_edge_from_unknown_source_rejected():
    doc = _base_doc(edges=[{"from": "ghost", "to": "finish"}])
    with pytest.raises(DagValidationError, match="unknown source"):
        _load(doc)


def test_unknown_entrypoint_rejected():
    doc = _base_doc(entrypoint="ghost")
    with pytest.raises(DagValidationError, match="unknown entrypoint"):
        _load(doc)


def test_unknown_terminal_state_rejected():
    doc = _base_doc(terminal_states=["ghost"])
    with pytest.raises(DagValidationError, match="terminal"):
        _load(doc)


# ---------------------------------------------------------------------------
# Conditional malformation
# ---------------------------------------------------------------------------
def test_conditional_unknown_predicate_rejected():
    doc = _base_doc(
        conditionals=[
            {"from": "start", "condition": "no_such_predicate", "routes": {"x": "finish"}}
        ]
    )
    with pytest.raises(DagValidationError, match="Unknown predicate"):
        _load(doc)


def test_conditional_unknown_route_target_rejected():
    doc = _base_doc(
        conditionals=[
            {"from": "start", "condition": "review_approved", "routes": {"approved": "ghost"}}
        ]
    )
    with pytest.raises(DagValidationError, match="unknown"):
        _load(doc)


def test_conditional_missing_routes_rejected():
    doc = _base_doc(conditionals=[{"from": "start", "condition": "review_approved"}])
    with pytest.raises(DagValidationError, match="routes"):
        _load(doc)


def test_conditional_unsafe_expression_rejected():
    doc = _base_doc(
        conditionals=[
            {
                "from": "start",
                "condition": "__import__('os').system('echo hi')",
                "routes": {"true": "finish"},
            }
        ]
    )
    with pytest.raises(DagValidationError):
        _load(doc)


# ---------------------------------------------------------------------------
# Context / retry / timeout malformation
# ---------------------------------------------------------------------------
def test_context_with_two_sources_rejected():
    doc = _base_doc(
        nodes=[
            {
                "id": "start",
                "verb": "route",
                "context": [{"text": "a", "file": "b.md"}],
            }
        ],
        edges=[],
    )
    with pytest.raises(DagValidationError, match="exactly one"):
        _load(doc)


def test_context_with_no_source_rejected():
    doc = _base_doc(
        nodes=[{"id": "start", "verb": "route", "context": [{"role": "context"}]}],
        edges=[],
    )
    with pytest.raises(DagValidationError, match="exactly one"):
        _load(doc)


def test_retry_non_integer_max_attempts_rejected():
    doc = _base_doc(
        nodes=[{"id": "start", "verb": "route", "retry": {"max_attempts": "many"}}],
        edges=[],
    )
    with pytest.raises(DagValidationError, match="max_attempts"):
        _load(doc)


def test_timeout_missing_seconds_rejected():
    doc = _base_doc(
        nodes=[{"id": "start", "verb": "route", "timeout": {"on_timeout": "rejected"}}],
        edges=[],
    )
    with pytest.raises(DagValidationError, match="seconds"):
        _load(doc)


# ---------------------------------------------------------------------------
# Cycle rejection
# ---------------------------------------------------------------------------
def test_cycle_rejected_by_default():
    doc = _base_doc(
        nodes=[
            {"id": "start", "verb": "route"},
            {"id": "finish", "verb": "route"},
        ],
        edges=[
            {"from": "start", "to": "finish"},
            {"from": "finish", "to": "start"},
        ],
    )
    with pytest.raises(DagValidationError, match="cycle"):
        _load(doc)


def test_cycle_allowed_when_opted_in():
    doc = _base_doc(
        nodes=[
            {"id": "start", "verb": "route"},
            {"id": "finish", "verb": "route"},
        ],
        edges=[
            {"from": "start", "to": "finish"},
            {"from": "finish", "to": "start"},
        ],
    )
    dag = build_dag(doc, registry=default_predicate_registry(), allow_cycles=True)
    assert dag.node_ids() == ("start", "finish")


# ---------------------------------------------------------------------------
# Compile-time malformation (normalized Dag that bypasses the loader)
# ---------------------------------------------------------------------------
def test_compile_rejects_unknown_entrypoint():
    dag = Dag(
        schema_version=1,
        graph=GraphMetadata(id="bad", checkpointer="none"),
        entrypoint="ghost",
        nodes=(Node(id="start", verb="route"),),
    )
    with pytest.raises(CompilerError, match="entrypoint"):
        compile_dag(dag)


def test_compile_rejects_unsupported_checkpointer_mode():
    dag = Dag(
        schema_version=1,
        graph=GraphMetadata(id="bad-cp", checkpointer="redis"),
        entrypoint="start",
        nodes=(Node(id="start", verb="route"),),
    )
    with pytest.raises(CompilerError, match="checkpointer"):
        compile_dag(dag)


def test_compile_rejects_unsupported_state_schema():
    dag = Dag(
        schema_version=1,
        graph=GraphMetadata(id="bad-state", state_schema="NotAState", checkpointer="none"),
        entrypoint="start",
        nodes=(Node(id="start", verb="route"),),
    )
    with pytest.raises(CompilerError, match="state schema"):
        compile_dag(dag)


def test_compile_rejects_non_dag():
    from dag_schema import DagCompiler

    with pytest.raises(CompilerError):
        DagCompiler("not a dag")  # type: ignore[arg-type]


def test_compile_rejects_unknown_verb_in_normalized_dag():
    # Contract resolution is lazy: the unknown verb surfaces when the node runs.
    from dag_schema import ContractError

    dag = Dag(
        schema_version=1,
        graph=GraphMetadata(id="bad-verb", checkpointer="none"),
        entrypoint="start",
        nodes=(Node(id="start", verb="frobnicate"),),
    )
    compiled = compile_dag(dag)
    with pytest.raises(ContractError, match="unknown verb"):
        compiled.graph.invoke({})


def test_compile_rejects_conditional_with_unknown_predicate():
    dag = Dag(
        schema_version=1,
        graph=GraphMetadata(id="bad-cond", checkpointer="none"),
        entrypoint="start",
        nodes=(Node(id="start", verb="route"), Node(id="finish", verb="route")),
        conditionals=(
            ConditionalTransition(
                source="start",
                condition="no_such_predicate",
                routes={"x": "finish"},
            ),
        ),
    )
    compiled = compile_dag(dag)
    # The router raises a CompilerError when the unknown predicate is evaluated.
    with pytest.raises(CompilerError, match="conditional transition"):
        compiled.graph.invoke({})
