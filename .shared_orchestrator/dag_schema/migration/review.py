"""Review a candidate YAML produced by the LLM conversion step.

The review is the *enforcement* half of the one-time migration aid.  It never
trusts the LLM output; it runs four independent checks and reports every
finding with a stable ``code`` so tests and CI can assert on them:

``yaml``
    The candidate parses with ``yaml.safe_load``.
``schema``
    :func:`dag_schema.validator.validate_dag_document` reports no errors
    (warnings are surfaced but do not block).
``parity``
    The candidate's nodes, edges, conditional routes and entrypoint match the
    :class:`~dag_schema.migration.workflow_source.WorkflowFacts` extracted from
    the Python workflow.
``compile``
    :func:`dag_schema.compiler.compile_dag` compiles the candidate into a
    LangGraph ``StateGraph`` with a stub contract (no LLM, no database), proving
    every node resolves to a handler.

A :class:`ReviewReport` is ``ok`` only when there are no error findings.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple, Union

from ..conditions import default_predicate_registry
from ..custom_nodes import orchestrator_custom_nodes
from ..loader import build_dag, parse_yaml
from ..types import Dag, normalize_target
from ..validator import validate_dag_document
from .workflow_source import WorkflowFacts

PathLike = Union[str, Path]

#: Severity levels used by :class:`ReviewFinding`.
SEVERITIES: Tuple[str, ...] = ("error", "warning", "info")


@dataclass(frozen=True)
class ReviewFinding:
    """A single review finding.

    ``code`` is a stable machine-readable identifier (``yaml_parse``,
    ``schema_error``, ``missing_node``, ``extra_node``, ``missing_edge``,
    ``extra_edge``, ``route_mismatch``, ``entrypoint_mismatch``,
    ``compile_error``, ``schema_warning``, ``ok``).
    """

    code: str
    message: str
    severity: str = "error"
    path: str = ""

    def __str__(self) -> str:
        location = f" ({self.path})" if self.path else ""
        return f"[{self.severity}] {self.code}: {self.message}{location}"

    def to_dict(self) -> Dict[str, str]:
        return {
            "code": self.code,
            "message": self.message,
            "severity": self.severity,
            "path": self.path,
        }


@dataclass
class ReviewReport:
    """Aggregate result of reviewing a candidate YAML document."""

    candidate_path: str = ""
    findings: List[ReviewFinding] = field(default_factory=list)
    dag: Optional[Dag] = None

    @property
    def errors(self) -> List[ReviewFinding]:
        return [f for f in self.findings if f.severity == "error"]

    @property
    def warnings(self) -> List[ReviewFinding]:
        return [f for f in self.findings if f.severity == "warning"]

    @property
    def ok(self) -> bool:
        return not self.errors

    def add(
        self,
        code: str,
        message: str,
        *,
        severity: str = "error",
        path: str = "",
    ) -> None:
        if severity not in SEVERITIES:
            raise ValueError(f"unknown severity {severity!r}; expected one of {SEVERITIES}")
        self.findings.append(
            ReviewFinding(code=code, message=message, severity=severity, path=path)
        )

    def codes(self) -> Tuple[str, ...]:
        return tuple(f.code for f in self.findings)

    def format(self) -> str:
        if not self.findings:
            return "Candidate YAML is valid and matches the workflow."
        header = f"Review of {self.candidate_path or '<candidate>'}:\n"
        return header + "\n".join(str(f) for f in self.findings)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "candidate_path": self.candidate_path,
            "ok": self.ok,
            "findings": [f.to_dict() for f in self.findings],
        }


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def review_candidate(
    candidate_path: PathLike,
    *,
    facts: Optional[WorkflowFacts] = None,
    graph_path: Optional[PathLike] = None,
    repo_root: Optional[PathLike] = None,
    compile_check: bool = True,
) -> ReviewReport:
    """Review the candidate YAML at ``candidate_path``.

    ``facts`` supplies the ground truth for the parity check.  When omitted it
    is extracted from ``graph_path`` (default ``.shared_orchestrator/graph.py``
    under ``repo_root``).  Pass ``graph_path=False`` to skip the parity check
    entirely (schema + compile only).  ``compile_check=False`` skips the
    compile dry run.
    """
    path = Path(candidate_path)
    if not path.is_absolute() and repo_root is not None:
        path = Path(repo_root) / path
    path = path.resolve()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        report = ReviewReport(candidate_path=str(path))
        report.add("io_error", f"cannot read candidate YAML: {exc}", path=str(path))
        return report

    if facts is None and graph_path is not False:
        facts = _resolve_facts(graph_path=graph_path, repo_root=repo_root)

    report = check_candidate(
        text,
        facts=facts,
        source=str(path),
        compile_check=compile_check,
    )
    report.candidate_path = str(path)
    return report


def check_candidate(
    text: str,
    *,
    facts: Optional[WorkflowFacts] = None,
    source: str = "<candidate>",
    compile_check: bool = True,
) -> ReviewReport:
    """Review candidate YAML *text* (the testable core of :func:`review_candidate`)."""
    report = ReviewReport(candidate_path=source)

    # 1. YAML parse.
    try:
        doc = parse_yaml(text, source=source)
    except Exception as exc:  # noqa: BLE001 - DagLoadError or yaml error
        report.add("yaml_parse", str(exc), path=source)
        return report
    if not isinstance(doc, Mapping):
        report.add(
            "yaml_parse",
            f"expected a mapping at the document root, got {type(doc).__name__}",
            path=source,
        )
        return report

    # 2. Schema validation (errors block, warnings are surfaced).
    result = validate_dag_document(
        doc,
        registry=default_predicate_registry(),
        custom_nodes=orchestrator_custom_nodes(),
        allow_cycles=True,
    )
    for issue in result.errors:
        report.add("schema_error", issue.message, path=issue.path)
    for issue in result.warnings:
        report.add("schema_warning", issue.message, severity="warning", path=issue.path)
    if not result.ok:
        return report

    # Normalize into a Dag (validation already passed).
    try:
        dag = build_dag(
            doc,
            registry=default_predicate_registry(),
            custom_nodes=orchestrator_custom_nodes(),
            allow_cycles=True,
        )
    except Exception as exc:  # noqa: BLE001 - DagValidationError
        report.add("schema_error", str(exc), path=source)
        return report
    report.dag = dag

    # 3. Parity against the extracted workflow facts.
    if facts is not None:
        _check_parity(report, dag, facts)

    # 4. Compile dry run.
    if compile_check:
        _check_compile(report, dag)

    if report.ok:
        report.add(
            "ok",
            "candidate parses, validates, matches the workflow and compiles",
            severity="info",
        )
    return report


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------
def _resolve_facts(
    *,
    graph_path: Optional[PathLike],
    repo_root: Optional[PathLike],
) -> Optional[WorkflowFacts]:
    """Extract workflow facts, returning ``None`` when the graph is missing."""
    from .workflow_source import extract_workflow_facts

    path = graph_path or ".shared_orchestrator/graph.py"  # type: ignore[assignment]
    try:
        return extract_workflow_facts(path, repo_root=repo_root)
    except FileNotFoundError:
        return None


def _check_parity(report: ReviewReport, dag: Dag, facts: WorkflowFacts) -> None:
    """Compare ``dag`` against the extracted workflow ``facts``."""
    candidate_nodes = set(dag.node_ids())
    expected_nodes = set(facts.nodes)
    for node_id in sorted(expected_nodes - candidate_nodes):
        report.add(
            "missing_node",
            f"workflow node {node_id!r} is missing from the candidate",
            path=f"$.nodes[{node_id}]",
        )
    for node_id in sorted(candidate_nodes - expected_nodes):
        report.add(
            "extra_node",
            f"candidate declares node {node_id!r} that is not in the workflow",
            path=f"$.nodes[{node_id}]",
        )

    candidate_edges = {(e.source, e.target) for e in dag.edges}
    expected_edges = set(facts.edges)
    for source, target in sorted(expected_edges - candidate_edges):
        report.add(
            "missing_edge",
            f"workflow edge {source!r} -> {target!r} is missing",
            path="$.edges",
        )
    for source, target in sorted(candidate_edges - expected_edges):
        report.add(
            "extra_edge",
            f"candidate declares edge {source!r} -> {target!r} that is not in the workflow",
            path="$.edges",
        )

    candidate_conditionals = {c.source: c for c in dag.conditionals}
    for expected in facts.conditionals:
        actual = candidate_conditionals.get(expected.source)
        if actual is None:
            report.add(
                "route_mismatch",
                f"workflow conditional from {expected.source!r} is missing",
                path=f"$.conditionals[{expected.source}]",
            )
            continue
        expected_routes = {
            str(key): normalize_target(target)
            for key, target in expected.routes.items()
            if target
        }
        actual_routes = {str(key): normalize_target(t) for key, t in actual.routes.items()}
        for key, target in sorted(expected_routes.items()):
            if actual_routes.get(key) != target:
                report.add(
                    "route_mismatch",
                    f"route {key!r} from {expected.source!r} should target "
                    f"{target!r}, found {actual_routes.get(key)!r}",
                    path=f"$.conditionals[{expected.source}].routes.{key}",
                )
        for key in sorted(set(actual_routes) - set(expected_routes)):
            report.add(
                "route_mismatch",
                f"candidate declares unexpected route {key!r} from {expected.source!r}",
                path=f"$.conditionals[{expected.source}].routes.{key}",
            )
        expected_default = (
            normalize_target(expected.default) if expected.default is not None else None
        )
        actual_default = normalize_target(actual.default) if actual.default is not None else None
        if expected_default != actual_default:
            report.add(
                "route_mismatch",
                f"default route from {expected.source!r} should be "
                f"{expected_default!r}, found {actual_default!r}",
                path=f"$.conditionals[{expected.source}].default",
            )

    if facts.entrypoint is not None and dag.entrypoint != facts.entrypoint:
        report.add(
            "entrypoint_mismatch",
            f"entrypoint should be {facts.entrypoint!r}, found {dag.entrypoint!r}",
            path="$.entrypoint",
        )


def _check_compile(report: ReviewReport, dag: Dag) -> None:
    """Compile ``dag`` with a stub contract to prove it is executable."""
    from ..compiler import compile_dag

    try:
        compiled = compile_dag(
            dag,
            services=_stub_services(),
            interactive=False,
            checkpointer=None,
        )
    except Exception as exc:  # noqa: BLE001 - CompilerError / ContractError
        report.add("compile_error", str(exc), path="$.nodes")
        return
    if compiled.entrypoint != dag.entrypoint:
        report.add(
            "compile_error",
            f"compiled entrypoint {compiled.entrypoint!r} != {dag.entrypoint!r}",
            path="$.entrypoint",
        )


def _stub_services() -> Dict[str, Any]:
    """Return inert services so a compile dry run needs no LLM or database."""
    return {
        "interactive": False,
        "llm": None,
        "memory": None,
        "store": None,
        "workspace": None,
        "reviewer": None,
        "skills": None,
        "telemetry": None,
    }


__all__ = [
    "ReviewFinding",
    "ReviewReport",
    "check_candidate",
    "review_candidate",
]
