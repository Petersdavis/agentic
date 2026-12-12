# One-time LLM-assisted conversion of the Python workflow into YAML

> **This is a migration aid, not a permanent exporter.**
> It exists to bootstrap `pipelines/orchestrator.yaml` once. There is no
> `graph.py → YAML` exporter in the codebase and there must not be one: the
> YAML is the canonical source of truth and is edited by hand (or by the UI)
> from here on. Once the YAML is validated and the compiled graph passes the
> parity tests, this process is retired.

The process has three steps:

1. **Extract** the workflow facts from the current Python graph
   (`dag_schema.migration.workflow_source`).
2. **Convert** those facts into YAML with an LLM, using a fixed prompt that
   embeds the schema catalogue (`dag_schema.migration.prompt`).
3. **Review** the generated YAML with the validator + a parity check against
   the extracted facts (`dag_schema.migration.review`).

Steps 1 and 3 are deterministic and testable. Step 2 is the only LLM step and
its output is *never trusted* — it must pass step 3.

---

## 1. Extract the workflow facts

```bash
python -m dag_schema.migration.cli prompt \
    --graph .shared_orchestrator/graph.py \
    --out /tmp/orchestrator_conversion_prompt.md
```

`workflow_source.extract_workflow_facts()` parses `graph.py` with `ast` (it
does **not** import or execute it) and records:

* the `create_orchestrator_graph()` factory and its `add_node` /
  `add_edge` / `add_conditional_edges` / `set_entry_point` calls;
* the `should_continue_*` routing helpers and the route keys they return;
* the `END` targets;
* the `MemorySaver` / checkpointer behaviour.

The result is a `WorkflowFacts` object with `nodes`, `edges`, `conditionals`,
`entrypoint`, `terminal_states` and `notes`. It is the *ground truth* the
generated YAML is compared against in step 3.

> The current `graph.py` is already compiled from YAML, so the extractor
> reports `compiled_from_yaml: true` and the facts are read from the pipeline
> YAML instead. The extractor still understands the legacy hand-wired form so
> the process can be re-run against an older revision of `graph.py`.

## 2. Convert with an LLM

The prompt produced in step 1 contains:

* the full schema reference (top-level keys, node keys, verb catalogue with
  required/optional args, context roles, retry/timeout keys, condition syntax);
* the extracted workflow facts;
* hard rules (one of `verb`/`custom` per node, prefer generic verbs, keep only
  genuinely special-purpose nodes custom, declare `allow_cycles` for bounded
  loops, keep layout out of execution metadata);
* the exact output contract (a single YAML document, no prose).

Paste it into any capable LLM (or feed it to the orchestrator's own
`llm_prompt` verb) and save the response verbatim to a candidate file:

```bash
# e.g. after pasting the prompt into an LLM
$EDITOR /tmp/orchestrator.candidate.yaml
```

The prompt is also available programmatically:

```python
from dag_schema.migration import build_conversion_prompt, extract_workflow_facts

facts = extract_workflow_facts(".shared_orchestrator/graph.py")
prompt = build_conversion_prompt(facts)
```

## 3. Review the generated YAML

```bash
python -m dag_schema.migration.cli review \
    --candidate /tmp/orchestrator.candidate.yaml \
    --graph .shared_orchestrator/graph.py
```

`review.review_candidate()` runs, in order:

1. **YAML parse** — `yaml.safe_load`; a syntax error is reported with the line.
2. **Schema validation** — `dag_schema.validator.validate_dag_document()` with
   the default predicate registry and the orchestrator custom-node registry.
   Errors block; warnings are reported.
3. **Parity check** — the candidate's nodes, edges, conditional routes and
   entrypoint are compared against the extracted `WorkflowFacts`. Missing or
   extra nodes/edges/routes are reported as errors.
4. **Compile dry-run** — `dag_schema.compiler.compile_dag()` is invoked with a
   stub contract (no LLM, no database) to prove the document compiles into a
   LangGraph `StateGraph` and that every node resolves to a handler.

The command exits non-zero when any error is found, so it can gate a commit:

```bash
python -m dag_schema.migration.cli review --candidate pipelines/orchestrator.yaml \
  && echo "YAML is valid and matches the workflow"
```

### Manual review checklist

Even when the automated review passes, a human should confirm:

- [ ] Every node has a `label` and a one-line `description`.
- [ ] Generic verbs are used wherever possible; custom nodes are justified.
- [ ] Each node's `context:` payloads point at real files (role prompts,
      `AGENTS.md`, `soul.md`, `skills.md`).
- [ ] `retry` / `timeout` metadata is present on every node.
- [ ] Conditional routes cover every route key the predicate can return, and
      `default` is set where a fallback is needed.
- [ ] `graph.metadata.allow_cycles: true` is set if the graph has bounded loops.
- [ ] `layout:` (if present) only contains cosmetic data.

## 4. Retire the aid

Once `pipelines/orchestrator.yaml` is committed and the parity tests in
`tests/test_dag_schema_compiler.py` / `tests/test_graph.py` pass, the
conversion aid has done its job. It is kept only as a documented, one-shot
tool — it is **not** wired into the runtime, the CLI entrypoint, or CI.
