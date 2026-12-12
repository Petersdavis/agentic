"""Render the LLM conversion prompt for the one-time YAML migration.

The prompt is assembled from three parts:

1. **Schema reference** — the top-level keys, node keys, verb catalogue (with
   required/optional args and inputs/outputs), context roles, retry/timeout
   keys and the condition syntax.  Everything is read from the live
   ``dag_schema`` modules so the prompt can never drift from the validator.
2. **Workflow facts** — the :class:`~dag_schema.migration.workflow_source.WorkflowFacts`
   extracted from the current Python graph.
3. **Rules + output contract** — the hard constraints the generated YAML must
   satisfy, and the instruction to emit a single YAML document with no prose.

The prompt is deterministic: the same facts always produce the same text, so
it can be snapshot-tested.
"""

from __future__ import annotations

from typing import List, Optional

from ..conditions import default_predicate_registry
from ..context import DEFAULT_CONTEXT_ROLE, SYSTEM_ROLES, USER_ROLES
from ..types import (
    CONDITIONAL_KEYS,
    CONTEXT_KEYS,
    CONTEXT_SOURCES,
    EDGE_KEYS,
    GRAPH_METADATA_KEYS,
    NODE_KEYS,
    RETRY_KEYS,
    SCHEMA_VERSION,
    SUPPORTED_SCHEMA_VERSIONS,
    TIMEOUT_KEYS,
    TOP_LEVEL_KEYS,
)
from ..verbs import verb_catalogue
from .workflow_source import WorkflowFacts

#: Hard rules the generated YAML must satisfy.
CONVERSION_RULES: tuple = (
    "Emit exactly one YAML document. No prose, no markdown fences, no comments "
    "outside the document.",
    "Set `schema_version` to the current supported version.",
    "Every node declares exactly one of `verb` (generic) or `custom`.",
    "Prefer a generic verb. Keep a node custom only when its behaviour is a "
    "multi-step transition that would lose atomicity if split.",
    "Every node must declare a `label`, a one-line `description`, a `retry` "
    "block and a `timeout` block.",
    "Use `context:` entries (file / text / state_key / blob) for prompt "
    "material; never hard-code prompt text in Python.",
    "Express conditional routing with `conditionals:` using a named predicate "
    "reference where one exists, otherwise a small expression string.",
    "Every conditional must declare `routes`; add `default` when a predicate "
    "can return a key that is not in `routes`.",
    "Declare `graph.metadata.allow_cycles: true` when the graph has bounded "
    "loops (retry / revision edges).",
    "Keep UI layout under the top-level `layout:` key only; never mix it into "
    "execution metadata.",
    "Do not invent nodes, edges or routes that are not in the workflow facts.",
)


def render_schema_reference() -> str:
    """Render the schema reference block from the live ``dag_schema`` modules."""
    lines: List[str] = []
    lines.append("## Schema reference (schema_version %d)" % SCHEMA_VERSION)
    lines.append("")
    lines.append("Supported schema versions: " + ", ".join(str(v) for v in SUPPORTED_SCHEMA_VERSIONS))
    lines.append("")
    lines.append("### Top-level keys")
    lines.append("")
    lines.append("```")
    lines.append(", ".join(TOP_LEVEL_KEYS))
    lines.append("```")
    lines.append("")
    lines.append("### `graph` metadata keys")
    lines.append("")
    lines.append("```")
    lines.append(", ".join(GRAPH_METADATA_KEYS))
    lines.append("```")
    lines.append("")
    lines.append("### Node keys")
    lines.append("")
    lines.append("```")
    lines.append(", ".join(NODE_KEYS))
    lines.append("```")
    lines.append("")
    lines.append("### Edge keys")
    lines.append("")
    lines.append("```")
    lines.append(", ".join(EDGE_KEYS))
    lines.append("```")
    lines.append("")
    lines.append("### Conditional transition keys")
    lines.append("")
    lines.append("```")
    lines.append(", ".join(CONDITIONAL_KEYS))
    lines.append("```")
    lines.append("")
    lines.append("### Context injection keys")
    lines.append("")
    lines.append("```")
    lines.append(", ".join(CONTEXT_KEYS))
    lines.append("```")
    lines.append("")
    lines.append(
        "Exactly one of "
        + ", ".join(f"`{s}`" for s in CONTEXT_SOURCES)
        + " must be set per context entry."
    )
    lines.append("")
    lines.append(
        "Context roles: system-level "
        + ", ".join(f"`{r}`" for r in SYSTEM_ROLES)
        + "; user-level "
        + ", ".join(f"`{r}`" for r in USER_ROLES)
        + f"; default `{DEFAULT_CONTEXT_ROLE}`."
    )
    lines.append("")
    lines.append("### Retry / timeout keys")
    lines.append("")
    lines.append("```")
    lines.append("retry: " + ", ".join(RETRY_KEYS))
    lines.append("timeout: " + ", ".join(TIMEOUT_KEYS))
    lines.append("```")
    lines.append("")
    lines.append(_render_verbs())
    lines.append("")
    lines.append(_render_conditions())
    return "\n".join(lines)


def build_conversion_prompt(
    facts: WorkflowFacts,
    *,
    extra_instructions: Optional[str] = None,
) -> str:
    """Render the full LLM conversion prompt for ``facts``.

    ``extra_instructions`` is appended verbatim (e.g. project-specific notes
    such as "the reviewer role prompt lives at roles/code-reviewer.md").
    """
    sections: List[str] = []
    sections.append(
        "# Task: convert a Python LangGraph workflow into a YAML DAG document"
    )
    sections.append("")
    sections.append(
        "You are performing a **one-time migration**. Read the workflow facts "
        "below and emit a single YAML document that describes the same graph "
        "using the schema in this prompt. Do not write an exporter; do not "
        "write Python. Output YAML only."
    )
    sections.append("")
    sections.append(render_schema_reference())
    sections.append("")
    sections.append(_render_facts(facts))
    sections.append("")
    sections.append(_render_rules())
    if extra_instructions:
        sections.append("")
        sections.append("## Additional project instructions")
        sections.append("")
        sections.append(extra_instructions.strip())
    sections.append("")
    sections.append("## Output")
    sections.append("")
    sections.append(
        "Respond with the YAML document only — no prose, no markdown fences."
    )
    return "\n".join(sections)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------
def _render_verbs() -> str:
    """Render the verb catalogue table from ``dag_schema.verbs``."""
    catalogue = verb_catalogue()
    lines: List[str] = ["### Verb catalogue", ""]
    lines.append("| verb | required args | optional args | inputs | outputs |")
    lines.append("|---|---|---|---|---|")
    for name in sorted(catalogue):
        spec = catalogue[name]
        required = ", ".join(spec["required_args"]) or "–"
        optional = ", ".join(sorted(spec["optional_args"])) or "–"
        inputs = ", ".join(spec["inputs"]) or "–"
        outputs = ", ".join(spec["outputs"]) or "–"
        lines.append(f"| `{name}` | {required} | {optional} | {inputs} | {outputs} |")
    lines.append("")
    lines.append("Verb descriptions:")
    lines.append("")
    for name in sorted(catalogue):
        lines.append(f"* `{name}` — {catalogue[name]['description']}")
    return "\n".join(lines)


def _render_conditions() -> str:
    """Render the condition syntax and the registered predicate names."""
    registry = default_predicate_registry()
    lines: List[str] = ["### Conditional routing", ""]
    lines.append(
        "A `condition` is either a **named predicate reference** (a bare "
        "identifier) or a **small expression string**. Detection rule: a bare "
        "identifier that is not `true`/`false`/`none` is a predicate; anything "
        "else is parsed as an expression."
    )
    lines.append("")
    lines.append("Registered predicates: " + ", ".join(f"`{n}`" for n in registry.names()))
    lines.append("")
    lines.append(
        "Expressions may use comparisons, `and`/`or`/`not`, literals, bare "
        "state names and `state.get(key[, default])`. No other calls, no "
        "attribute access, max 400 characters. Expression conditions return "
        "the route keys `\"true\"` / `\"false\"`."
    )
    lines.append("")
    lines.append(
        "`routes` maps a route key to a target node id (or `__end__`). An "
        "unmatched route key falls back to `default`, then to `__end__`."
    )
    return "\n".join(lines)


def _render_facts(facts: WorkflowFacts) -> str:
    """Render the extracted workflow facts as a readable block."""
    lines: List[str] = ["## Workflow facts (extracted from the Python graph)", ""]
    lines.append(f"Source: `{facts.source_path}`")
    lines.append(f"Factory: `{facts.factory}`")
    lines.append(f"Compiled from YAML: `{facts.compiled_from_yaml}`")
    if facts.pipeline_path:
        lines.append(f"Pipeline path: `{facts.pipeline_path}`")
    lines.append("")
    lines.append("### Nodes (in declaration order)")
    lines.append("")
    for node_id in facts.nodes:
        lines.append(f"* `{node_id}`")
    if not facts.nodes:
        lines.append("* (none found)")
    lines.append("")
    lines.append("### Unconditional edges")
    lines.append("")
    for source, target in facts.edges:
        lines.append(f"* `{source}` -> `{target}`")
    if not facts.edges:
        lines.append("* (none found)")
    lines.append("")
    lines.append("### Conditional transitions")
    lines.append("")
    for conditional in facts.conditionals:
        router = conditional.router or "<unknown router>"
        lines.append(f"* from `{conditional.source}` via `{router}`")
        for key, target in conditional.routes.items():
            lines.append(f"  * `{key}` -> `{target or '<unknown>'}`")
        if conditional.default is not None:
            lines.append(f"  * default -> `{conditional.default}`")
    if not facts.conditionals:
        lines.append("* (none found)")
    lines.append("")
    lines.append("### Entrypoint / terminal states")
    lines.append("")
    lines.append(f"* entrypoint: `{facts.entrypoint}`")
    lines.append(
        "* terminal states: " + ", ".join(f"`{t}`" for t in facts.terminal_states)
    )
    if facts.routers:
        # Only populated for legacy hand-wired sources; the current workflow
        # routes declaratively through the pipeline YAML.
        lines.append("")
        lines.append("### Routing helpers")
        lines.append("")
        for name, keys in facts.routers.items():
            rendered = ", ".join(f"`{k}`" for k in keys) or "(delegates)"
            lines.append(f"* `{name}` returns {rendered}")
    if facts.notes:
        lines.append("")
        lines.append("### Notes")
        lines.append("")
        for note in facts.notes:
            lines.append(f"* {note}")
    return "\n".join(lines)


def _render_rules() -> str:
    """Render the hard rules the generated YAML must satisfy."""
    lines: List[str] = ["## Rules", ""]
    for idx, rule in enumerate(CONVERSION_RULES, start=1):
        lines.append(f"{idx}. {rule}")
    return "\n".join(lines)


__all__ = [
    "CONVERSION_RULES",
    "build_conversion_prompt",
    "render_schema_reference",
]
