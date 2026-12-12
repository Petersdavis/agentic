"""One-time LLM-assisted migration aid: Python workflow -> YAML DAG.

This package is **not** part of the runtime.  It exists to bootstrap the
canonical pipeline YAML (``pipelines/orchestrator.yaml``) from the existing
Python workflow exactly once, and is then retired.  There is deliberately no
permanent ``graph.py -> YAML`` exporter: the YAML is the source of truth and is
edited by hand (or by the UI) afterwards.

The process has three steps, each in its own module:

``workflow_source``
    Extract the workflow *facts* (nodes, edges, conditional routes, entrypoint,
    terminal states) from the current Python graph with :mod:`ast`.  The graph
    is parsed, never imported or executed.
``prompt``
    Render the LLM conversion prompt: the schema catalogue + the extracted
    facts + hard rules + the output contract.
``review``
    Review a candidate YAML: parse, validate with
    :func:`dag_schema.validator.validate_dag_document`, compare against the
    extracted facts (parity) and compile it with a stub contract (dry run).
``cli``
    ``python -m dag_schema.migration.cli {prompt,review,check}``.

Typical use
-----------
.. code-block:: bash

    python -m dag_schema.migration.cli prompt --out /tmp/prompt.md
    # ... paste /tmp/prompt.md into an LLM, save the reply ...
    python -m dag_schema.migration.cli review --candidate /tmp/candidate.yaml

.. code-block:: python

    from dag_schema.migration import (
        extract_workflow_facts, build_conversion_prompt, review_candidate,
    )

    facts = extract_workflow_facts(".shared_orchestrator/graph.py")
    prompt = build_conversion_prompt(facts)
    report = review_candidate("pipelines/orchestrator.yaml", facts=facts)
    assert report.ok, report.format()
"""

from __future__ import annotations

from .prompt import build_conversion_prompt, render_schema_reference
from .review import (
    ReviewFinding,
    ReviewReport,
    check_candidate,
    review_candidate,
)
from .workflow_source import (
    WorkflowFacts,
    extract_workflow_facts,
    extract_workflow_facts_from_source,
)

__all__ = [
    # workflow_source
    "WorkflowFacts",
    "extract_workflow_facts",
    "extract_workflow_facts_from_source",
    # prompt
    "build_conversion_prompt",
    "render_schema_reference",
    # review
    "ReviewFinding",
    "ReviewReport",
    "check_candidate",
    "review_candidate",
]
