"""Command-line entrypoint for the one-time YAML migration aid.

Usage
-----
.. code-block:: bash

    # 1. Render the LLM conversion prompt from the current Python workflow.
    python -m dag_schema.migration.cli prompt --out /tmp/prompt.md

    # 2. (paste the prompt into an LLM, save the reply as candidate.yaml)

    # 3. Review the candidate: parse + validate + parity + compile dry run.
    python -m dag_schema.migration.cli review --candidate /tmp/candidate.yaml

    # 4. Validate an existing pipeline without a parity check.
    python -m dag_schema.migration.cli check pipelines/orchestrator.yaml

Exit codes: ``0`` success, ``1`` review errors, ``2`` usage / IO error.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Optional, Sequence

from .prompt import build_conversion_prompt
from .review import review_candidate
from .workflow_source import extract_workflow_facts

#: Default graph module, relative to the repository root.
DEFAULT_GRAPH = ".shared_orchestrator/graph.py"


def build_parser() -> argparse.ArgumentParser:
    """Return the argument parser for the migration CLI."""
    parser = argparse.ArgumentParser(
        prog="python -m dag_schema.migration.cli",
        description=(
            "One-time LLM-assisted migration aid: convert the Python workflow "
            "into a YAML DAG and review the result. Not part of the runtime."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    prompt = sub.add_parser(
        "prompt",
        help="render the LLM conversion prompt from the current Python workflow",
    )
    prompt.add_argument("--graph", default=DEFAULT_GRAPH, help="path to the graph module")
    prompt.add_argument("--repo-root", default=None, help="repository root")
    prompt.add_argument("--out", default=None, help="write the prompt to this file")
    prompt.add_argument(
        "--extra-instructions",
        default=None,
        help="extra project-specific instructions appended to the prompt",
    )
    prompt.set_defaults(func=_cmd_prompt)

    review = sub.add_parser(
        "review",
        help="review a candidate YAML: parse + validate + parity + compile dry run",
    )
    review.add_argument("--candidate", required=True, help="candidate YAML file")
    review.add_argument("--graph", default=DEFAULT_GRAPH, help="path to the graph module")
    review.add_argument("--repo-root", default=None, help="repository root")
    review.add_argument(
        "--no-compile",
        action="store_true",
        help="skip the compile dry run",
    )
    review.set_defaults(func=_cmd_review)

    check = sub.add_parser(
        "check",
        help="validate an existing pipeline YAML without a parity check",
    )
    check.add_argument("candidate", help="pipeline YAML file")
    check.add_argument(
        "--no-compile",
        action="store_true",
        help="skip the compile dry run",
    )
    check.set_defaults(func=_cmd_check)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Run the migration CLI and return a process exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except FileNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def _cmd_prompt(args: argparse.Namespace) -> int:
    facts = extract_workflow_facts(args.graph, repo_root=args.repo_root)
    prompt = build_conversion_prompt(facts, extra_instructions=args.extra_instructions)
    if args.out:
        Path(args.out).write_text(prompt, encoding="utf-8")
        print(f"wrote conversion prompt to {args.out}")
    else:
        print(prompt)
    return 0


def _cmd_review(args: argparse.Namespace) -> int:
    repo_root = args.repo_root or _infer_repo_root(args.graph)
    report = review_candidate(
        args.candidate,
        graph_path=args.graph,
        repo_root=repo_root,
        compile_check=not args.no_compile,
    )
    print(report.format())
    return 0 if report.ok else 1


def _infer_repo_root(graph_path: str) -> Optional[str]:
    """Infer the repository root from a ``.shared_orchestrator/graph.py`` path.

    Returns ``None`` when the graph path does not live under a
    ``.shared_orchestrator`` directory, so the extractor falls back to its own
    defaults.
    """
    path = Path(graph_path).resolve()
    for parent in path.parents:
        if parent.name == ".shared_orchestrator":
            return str(parent.parent)
    return None


def _cmd_check(args: argparse.Namespace) -> int:
    report = review_candidate(
        args.candidate,
        facts=None,
        graph_path=False,
        compile_check=not args.no_compile,
    )
    print(report.format())
    return 0 if report.ok else 1


if __name__ == "__main__":  # pragma: no cover - exercised via subprocess
    sys.exit(main())
