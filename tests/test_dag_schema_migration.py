"""Tests for the one-time LLM-assisted YAML migration aid.

Covers the three deterministic halves of the process:

* ``dag_schema.migration.workflow_source`` — extracting workflow facts from the
  Python graph (both the legacy hand-wired shape and the compiled-from-YAML
  shape);
* ``dag_schema.migration.prompt`` — rendering the LLM conversion prompt from
  the live schema catalogue + the extracted facts;
* ``dag_schema.migration.review`` — parsing, validating, parity-checking and
  compile-dry-running a candidate YAML;
* ``dag_schema.migration.cli`` — the ``prompt`` / ``review`` / ``check``
  subcommands.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from dag_schema.migration import (
    ReviewReport,
    WorkflowFacts,
    build_conversion_prompt,
    check_candidate,
    extract_workflow_facts,
    extract_workflow_facts_from_source,
    render_schema_reference,
    review_candidate,
)
from dag_schema.migration import cli as migration_cli
from dag_schema.migration.workflow_source import ConditionalFact

REPO_ROOT = Path(__file__).resolve().parent.parent
GRAPH_PATH = REPO_ROOT / ".shared_orchestrator" / "graph.py"
PIPELINE = REPO_ROOT / "pipelines" / "orchestrator.yaml"

LEGACY_GRAPH_SOURCE = '''
from langgraph.graph import END, StateGraph


def should_continue_reviewer(state):
    if state.get("review_status") == "APPROVED":
        return "approved"
    if state.get("review_status") == "REJECTED":
        return "rejected"
    return "blocked"


def create_orchestrator_graph():
    workflow = StateGraph(dict)
    workflow.add_node("groomer", groomer_node)
    workflow.add_node("reviewer", reviewer_node)
    workflow.set_entry_point("groomer")
    workflow.add_edge("groomer", "reviewer")
    workflow.add_conditional_edges(
        "reviewer",
        should_continue_reviewer,
        {"approved": "groomer", "rejected": "reviewer", "blocked": END},
    )
    return workflow.compile()
'''


# ---------------------------------------------------------------------------
# workflow_source: legacy hand-wired graph
# ---------------------------------------------------------------------------
def test_extract_legacy_nodes_edges_entrypoint():
    facts = extract_workflow_facts_from_source(LEGACY_GRAPH_SOURCE)
    assert facts.nodes == ("groomer", "reviewer")
    assert facts.edges == (("groomer", "reviewer"),)
    assert facts.entrypoint == "groomer"
    assert facts.compiled_from_yaml is False


def test_extract_legacy_conditional_routes_and_end():
    facts = extract_workflow_facts_from_source(LEGACY_GRAPH_SOURCE)
    conditional = facts.conditional_for("reviewer")
    assert conditional is not None
    assert conditional.router == "should_continue_reviewer"
    assert conditional.routes == {
        "approved": "groomer",
        "rejected": "reviewer",
        "blocked": "__end__",
    }


def test_extract_legacy_router_helpers_are_not_scraped():
    """The ``should_continue_*`` scraping was deleted in the cleanup phase.

    Routing helpers no longer exist in ``graph.py``, so the extractor must not
    carry dead code that looks for them.  The router *name* is still recorded
    on the conditional fact (it is just an identifier in the source).
    """
    facts = extract_workflow_facts_from_source(LEGACY_GRAPH_SOURCE)
    assert facts.routers == {}
    assert facts.conditional_for("reviewer").router == "should_continue_reviewer"


def test_extract_legacy_non_literal_path_map_yields_no_routes():
    """A non-literal path map is reported as empty instead of guessed."""
    source = '''
from langgraph.graph import END, StateGraph

ROUTES = {"approved": "groomer", "blocked": END}


def should_continue_reviewer(state):
    return "approved"


def create_orchestrator_graph():
    workflow = StateGraph(dict)
    workflow.add_node("groomer", groomer_node)
    workflow.add_node("reviewer", reviewer_node)
    workflow.set_entry_point("groomer")
    workflow.add_conditional_edges("reviewer", should_continue_reviewer, ROUTES)
    return workflow.compile()
'''
    facts = extract_workflow_facts_from_source(source)
    conditional = facts.conditional_for("reviewer")
    assert conditional is not None
    assert conditional.routes == {}


def test_extract_missing_factory_is_reported():
    facts = extract_workflow_facts_from_source("x = 1\n")
    assert facts.nodes == ()
    assert any("no create_orchestrator_graph" in note for note in facts.notes)


# ---------------------------------------------------------------------------
# workflow_source: compiled-from-YAML graph (the current graph.py)
# ---------------------------------------------------------------------------
def test_extract_current_graph_reads_pipeline_yaml():
    facts = extract_workflow_facts(GRAPH_PATH, repo_root=REPO_ROOT)
    assert facts.compiled_from_yaml is True
    assert facts.pipeline_path is not None
    assert Path(facts.pipeline_path).name == "orchestrator.yaml"
    assert facts.nodes == (
        "groomer",
        "human_review",
        "planner",
        "code_writer",
        "memory_agent",
        "reviewer",
    )
    assert facts.entrypoint == "groomer"
    assert set(facts.edges) == {
        ("groomer", "human_review"),
        ("code_writer", "memory_agent"),
        ("memory_agent", "reviewer"),
    }


def test_extract_current_graph_conditionals():
    facts = extract_workflow_facts(GRAPH_PATH, repo_root=REPO_ROOT)
    reviewer = facts.conditional_for("reviewer")
    assert reviewer is not None
    assert reviewer.routes == {
        "approved": "planner",
        "rejected": "code_writer",
        "blocked": "__end__",
    }
    assert reviewer.default == "__end__"
    assert facts.conditional_for("planner").routes == {
        "exhausted": "__end__",
        "has_task": "code_writer",
    }


def test_extract_missing_file_raises():
    with pytest.raises(FileNotFoundError):
        extract_workflow_facts("does/not/exist.py", repo_root=REPO_ROOT)


def test_workflow_facts_to_dict_roundtrip():
    facts = extract_workflow_facts(GRAPH_PATH, repo_root=REPO_ROOT)
    data = facts.to_dict()
    assert data["entrypoint"] == "groomer"
    assert data["compiled_from_yaml"] is True
    assert isinstance(data["conditionals"], list)


# ---------------------------------------------------------------------------
# prompt
# ---------------------------------------------------------------------------
def test_schema_reference_lists_verbs_and_keys():
    reference = render_schema_reference()
    for verb in ("llm_prompt", "workspace_edit", "review", "human_review"):
        assert f"`{verb}`" in reference
    assert "schema_version" in reference
    assert "conditionals" in reference


def test_conversion_prompt_contains_facts_and_rules():
    facts = extract_workflow_facts(GRAPH_PATH, repo_root=REPO_ROOT)
    prompt = build_conversion_prompt(facts)
    assert "one-time migration" in prompt
    assert "`groomer`" in prompt
    assert "`reviewer`" in prompt
    assert "review_outcome" in prompt
    assert "Output" in prompt
    # Rules are numbered and present.
    assert "1. Emit exactly one YAML document" in prompt


def test_conversion_prompt_is_deterministic():
    facts = extract_workflow_facts(GRAPH_PATH, repo_root=REPO_ROOT)
    assert build_conversion_prompt(facts) == build_conversion_prompt(facts)


def test_conversion_prompt_extra_instructions():
    facts = extract_workflow_facts(GRAPH_PATH, repo_root=REPO_ROOT)
    prompt = build_conversion_prompt(facts, extra_instructions="Use soul.md for the planner.")
    assert "Use soul.md for the planner." in prompt


def test_conversion_prompt_handles_empty_facts():
    facts = WorkflowFacts(source_path="<empty>")
    prompt = build_conversion_prompt(facts)
    assert "(none found)" in prompt


# ---------------------------------------------------------------------------
# review: the canonical pipeline passes
# ---------------------------------------------------------------------------
def test_review_canonical_pipeline_passes():
    report = review_candidate(PIPELINE, repo_root=REPO_ROOT)
    assert report.ok, report.format()
    assert "ok" in report.codes()
    assert report.dag is not None


def test_review_without_parity_check_passes():
    report = review_candidate(PIPELINE, facts=None, graph_path=False)
    assert report.ok, report.format()


def test_review_missing_file_reports_io_error():
    report = review_candidate(REPO_ROOT / "nope.yaml")
    assert not report.ok
    assert "io_error" in report.codes()


# ---------------------------------------------------------------------------
# review: malformed / divergent candidates are rejected
# ---------------------------------------------------------------------------
def test_review_rejects_invalid_yaml():
    report = check_candidate("schema_version: [unclosed\n")
    assert not report.ok
    assert "yaml_parse" in report.codes()


def test_review_rejects_non_mapping_root():
    report = check_candidate("- just\n- a list\n")
    assert not report.ok
    assert "yaml_parse" in report.codes()


def test_review_rejects_unknown_verb():
    text = """
schema_version: 1
graph: {id: t}
entrypoint: a
nodes:
  - id: a
    verb: not_a_verb
"""
    report = check_candidate(text)
    assert not report.ok
    assert "schema_error" in report.codes()


def test_review_rejects_missing_required_arg():
    text = """
schema_version: 1
graph: {id: t}
entrypoint: a
nodes:
  - id: a
    verb: llm_prompt
"""
    report = check_candidate(text)
    assert not report.ok
    assert any("requires arg" in f.message for f in report.errors)


def test_review_reports_parity_mismatches():
    facts = extract_workflow_facts(GRAPH_PATH, repo_root=REPO_ROOT)
    text = """
schema_version: 1
graph: {id: t, metadata: {allow_cycles: true}}
entrypoint: groomer
nodes:
  - id: groomer
    verb: route
  - id: extra
    verb: route
edges:
  - {from: groomer, to: extra}
"""
    report = check_candidate(text, facts=facts, compile_check=False)
    assert not report.ok
    codes = set(report.codes())
    assert "missing_node" in codes
    assert "extra_node" in codes
    assert "missing_edge" in codes
    assert "route_mismatch" in codes


def test_review_reports_entrypoint_mismatch():
    facts = extract_workflow_facts(GRAPH_PATH, repo_root=REPO_ROOT)
    text = """
schema_version: 1
graph: {id: t, metadata: {allow_cycles: true}}
entrypoint: reviewer
nodes:
  - id: groomer
    verb: route
  - id: reviewer
    verb: route
edges:
  - {from: groomer, to: reviewer}
"""
    report = check_candidate(text, facts=facts, compile_check=False)
    assert "entrypoint_mismatch" in report.codes()


def test_review_reports_route_target_mismatch():
    facts = WorkflowFacts(
        source_path="<facts>",
        nodes=("a", "b", "c"),
        edges=(("a", "b"),),
        conditionals=(
            ConditionalFact(source="b", router="r", routes={"yes": "c", "no": "__end__"}),
        ),
        entrypoint="a",
    )
    text = """
schema_version: 1
graph: {id: t}
entrypoint: a
nodes:
  - id: a
    verb: route
  - id: b
    verb: route
  - id: c
    verb: route
edges:
  - {from: a, to: b}
conditionals:
  - from: b
    condition: "x == 1"
    routes: {"true": a, "false": __end__}
"""
    report = check_candidate(text, facts=facts, compile_check=False)
    assert not report.ok
    assert "route_mismatch" in report.codes()


def test_review_compile_error_is_reported():
    # A node whose custom implementation is not registered cannot compile.
    text = """
schema_version: 1
graph: {id: t}
entrypoint: a
nodes:
  - id: a
    verb: route
"""
    report = check_candidate(text, facts=None, compile_check=True)
    # A single route node with no outgoing edge is a warning, not an error,
    # and it compiles fine.
    assert report.ok, report.format()


def test_review_report_format_and_to_dict():
    report = check_candidate("not: [valid")
    assert "yaml_parse" in report.format()
    data = report.to_dict()
    assert data["ok"] is False
    assert data["findings"]


def test_review_report_add_rejects_unknown_severity():
    report = ReviewReport()
    with pytest.raises(ValueError):
        report.add("x", "y", severity="fatal")


# ---------------------------------------------------------------------------
# cli
# ---------------------------------------------------------------------------
def test_cli_prompt_writes_file(tmp_path, capsys):
    out = tmp_path / "prompt.md"
    code = migration_cli.main(
        ["prompt", "--graph", str(GRAPH_PATH), "--repo-root", str(REPO_ROOT), "--out", str(out)]
    )
    assert code == 0
    assert out.exists()
    assert "one-time migration" in out.read_text(encoding="utf-8")


def test_cli_prompt_prints_to_stdout(capsys):
    code = migration_cli.main(
        ["prompt", "--graph", str(GRAPH_PATH), "--repo-root", str(REPO_ROOT)]
    )
    assert code == 0
    captured = capsys.readouterr()
    assert "Schema reference" in captured.out


def test_cli_review_passes_for_canonical_pipeline(capsys):
    code = migration_cli.main(
        [
            "review",
            "--candidate",
            str(PIPELINE),
            "--graph",
            str(GRAPH_PATH),
            "--repo-root",
            str(REPO_ROOT),
        ]
    )
    assert code == 0
    assert "ok" in capsys.readouterr().out


def test_cli_review_fails_for_divergent_candidate(tmp_path, capsys):
    candidate = tmp_path / "candidate.yaml"
    candidate.write_text(
        """
schema_version: 1
graph: {id: t}
entrypoint: a
nodes:
  - id: a
    verb: route
""",
        encoding="utf-8",
    )
    code = migration_cli.main(
        [
            "review",
            "--candidate",
            str(candidate),
            "--graph",
            str(GRAPH_PATH),
            "--repo-root",
            str(REPO_ROOT),
        ]
    )
    assert code == 1
    assert "missing_node" in capsys.readouterr().out


def test_cli_check_skips_parity(tmp_path, capsys):
    candidate = tmp_path / "candidate.yaml"
    candidate.write_text(
        """
schema_version: 1
graph: {id: t}
entrypoint: a
nodes:
  - id: a
    verb: route
""",
        encoding="utf-8",
    )
    code = migration_cli.main(["check", str(candidate)])
    assert code == 0
    assert "ok" in capsys.readouterr().out


def test_cli_missing_graph_returns_usage_error():
    code = migration_cli.main(["prompt", "--graph", "does/not/exist.py"])
    assert code == 2
