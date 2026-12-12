# DAG Pipeline Quickstart (for contributors)

This is the task-oriented companion to the full reference in
[`dag_schema.md`](dag_schema.md). Read this first if you want to **edit or add
a pipeline** without reading the implementation. Every section answers a
"how do I…" question and links to the reference for the exhaustive detail.

The canonical pipeline lives at
[`pipelines/orchestrator.yaml`](../pipelines/orchestrator.yaml); it is the
worked example referenced throughout.

---

## 0. The 60-second mental model

A pipeline is **one YAML document**. It has:

* `graph` — execution metadata (id, checkpointer, interactive, …);
* `entrypoint` — the node the run starts at;
* `nodes` — what runs (each is a **generic verb** or a **custom node**);
* `edges` — unconditional "always go here next" transitions;
* `conditionals` — "go here depending on state" transitions;
* `terminal_states` — node ids that end the run;
* `layout` — **cosmetic only**, never executed.

The runtime parses the YAML into a normalized `Dag`, validates it, and compiles
it into a LangGraph `StateGraph`. You never write graph-wiring Python to add a
pipeline — you edit YAML.

```bash
# Validate a pipeline (no side effects, no LLM needed):
PYTHONPATH=.shared_orchestrator python -m dag_schema.migration.cli check \
    pipelines/orchestrator.yaml
```

---

## 1. Schema fields at a glance

Full field tables are in [`dag_schema.md` §1–§6](dag_schema.md#1-document-shape).
The minimum viable document is:

```yaml
schema_version: 1
graph:
  id: my_pipeline
entrypoint: start
nodes:
  - id: start
    verb: llm_prompt
    args: {role: planner}
edges:
  - {from: start, to: __end__}
```

| block | required | what it controls |
|-------|----------|------------------|
| `schema_version` | yes | must be `1` (see `SUPPORTED_SCHEMA_VERSIONS`) |
| `graph` | yes | execution metadata; `graph.metadata.allow_cycles: true` permits loops |
| `entrypoint` | yes | first node id |
| `nodes` | yes | list of node definitions |
| `edges` | no | unconditional transitions |
| `conditionals` | no | conditional transitions |
| `terminal_states` | no | node ids that end the run (`__end__` is always terminal) |
| `layout` | no | UI coordinates/styling — stripped before execution |

Unknown keys at any level are **rejected**, so a typo fails loudly instead of
being silently ignored.

---

## 2. How do I add a node?

Pick the smallest thing that works:

1. **Reuse a generic verb** (preferred). Most nodes are just a verb plus a
   `context:` payload and a few `args:`. See §3.
2. **Register a custom node** only when the behaviour is genuinely
   special-purpose (multi-step plan mutation, atomic task selection, …). See §4.

A node declares **exactly one** of `verb:` or `custom:`:

```yaml
- id: code_writer
  verb: workspace_edit          # generic
  args: {preserve_on_failure: true}
  context:
    - {file: .shared_orchestrator/roles/code-writer.md, role: system_prompt}
```

---

## 3. How do I add a new generic verb?

Only add a verb when the behaviour is **reusable across nodes**. If it is a
one-off, make it a custom node instead (§4).

1. **Declare the contract** in `.shared_orchestrator/dag_schema/verbs.py`:
   * add the name + description to `VERB_DESCRIPTIONS`;
   * add required keys to `VERB_REQUIRED_ARGS`;
   * add optional keys (with defaults) to `VERB_OPTIONAL_ARGS`;
   * add the state keys it reads to `VERB_INPUTS` and writes to `VERB_OUTPUTS`.
2. **Implement the handler** in `.shared_orchestrator/dag_schema/handlers.py`:

   ```python
   def handle_my_verb(invocation: NodeInvocation) -> NodeResult:
       # invocation.args, invocation.state, invocation.context, invocation.services
       return NodeResult(update={"some_state_key": value}, logs=["did the thing"])
   ```

   and register it in `builtin_handlers()`.
3. **Test it** in `tests/test_dag_schema_verbs.py` (contract) and
   `tests/test_dag_schema_handlers.py` (behaviour).

The validator now accepts `verb: my_verb` and enforces its `args` contract
automatically. The handler signature is uniform — see
[`dag_schema.md` §8a.1](dag_schema.md#8a1-the-uniform-handler-signature).

---

## 4. How do I add a custom node?

Use a custom node when no generic verb fits (e.g. the `groomer` and `planner`
nodes, which mutate the plan store as a multi-step transition).

1. **Register a `CustomNodeSpec`** with the runtime:

   ```python
   from dag_schema import CustomNodeSpec, NodeResult

   contract.register_custom_node(
       CustomNodeSpec(
           name="my_node",
           callable_path="nodes.my_module:my_node_exec",  # or "" + handler=
           inputs=("current_task",),
           outputs=("my_output",),
       ),
       handler=lambda inv: NodeResult(update={"my_output": ...}),
   )
   ```

   `callable_path` is a dotted `module:attr` path (imported lazily) or empty
   when you pass `handler=` directly.
2. **Reference it from YAML** with `custom: my_node`.
3. **Pass the registry to the loader** so unknown names are rejected early:

   ```python
   dag = load_dag("pipelines/orchestrator.yaml",
                  registry=default_predicate_registry(),
                  custom_nodes=contract.custom_nodes,
                  allow_cycles=True)
   ```

`build_default_contract()` pre-registers the orchestrator's custom nodes
(`groomer`, `planner`, `memory_agent`). See
[`dag_schema.md` §8a.4–§8a.5](dag_schema.md#8a4-registering-custom-nodes) for
which nodes stay custom and why.

---

## 5. How do I write a condition?

A `conditionals:` entry routes out of a node based on state. The `condition:`
field is **auto-detected** as either a *named predicate* or a small
*expression string*.

### 5a. Named predicate (recommended)

```yaml
conditionals:
  - from: reviewer
    condition: review_outcome          # a registered predicate
    routes:
      approved: planner
      rejected: code_writer
      blocked: __end__
    default: __end__
```

A condition is treated as a **named predicate** when it matches
`^[A-Za-z_][A-Za-z0-9_]*$` and is not a reserved literal (`true`/`false`/`none`).
Predicates are `state -> route_key` callables registered in a
`PredicateRegistry`; unknown names are validation errors. The default registry
ships `review_approved`, `review_rejected`, `review_blocked`, `review_outcome`,
`has_current_task`, `plan_exhausted`, `groomer_approved` (full table in
[`dag_schema.md` §3.2](dag_schema.md#32-conditional-transitions--the-pinned-decision)).

To add a predicate:

```python
from dag_schema import PredicateRegistry

registry = PredicateRegistry()
registry.register("my_predicate", lambda state: "yes" if state.get("x") else "no")
```

### 5b. Expression string (simple local checks)

```yaml
conditionals:
  - from: reviewer
    condition: "review_status == 'APPROVED'"
    routes:
      "true": planner
      "false": code_writer
    default: __end__
```

Expressions are parsed with `ast` and evaluated against the state with a strict
allow-list: comparisons, `and`/`or`/`not`, literals, bare state names and
`state.get(key[, default])`. Attribute access, other calls, lambdas,
comprehensions and imports are rejected. Expression conditions return the route
keys `"true"` / `"false"`.

### 5c. Route resolution rules

* `routes` maps a route key → target node id (or `END`).
* Route keys are normalized (`True`/`"yes"` → `"true"`).
* If a predicate returns a key not in `routes`, the transition's `default` is
  used; with no `default`, the run ends.

You can evaluate routing without building a graph:

```python
from dag_schema import default_predicate_registry
from dag_schema.routing import route, resolve_route, RoutingRule

route("review_outcome", {"review_status": "APPROVED"}, default_predicate_registry())
# -> "approved"
```

---

## 6. How does extra context injection work?

`context:` on a node declares extra payloads injected into that node's
prompt/execution. Each entry resolves **exactly one** source:

```yaml
context:
  - {file: .shared_orchestrator/roles/code-writer.md, role: system_prompt}
  - {file: AGENTS.md, role: instructions}
  - {text: "Free-form block", role: context}
  - {state_key: memory_context, role: memory, optional: true}
  - {blob: soul, role: soul, optional: true}
```

| source | resolves to |
|--------|-------------|
| `file` | file contents, relative to the repo root (`soul.md`, `skills.md`, role prompts, `AGENTS.md`) |
| `text` | the literal string |
| `state_key` | the value of that key in runtime state (lists newline-joined) |
| `blob` | a named payload from the `context_blobs` service — inject arbitrary files/blobs **without editing the YAML** |

`role:` labels the payload (`system_prompt`, `instructions`, `skill`, `soul`,
`memory`, `feedback`, `diff`, `validation`, `context`); `optional: true` makes a
missing file/state key/blob resolve to empty instead of raising.

This is the mechanism that lets one generic verb replace several legacy nodes:
the difference between a "coder" node and a "reviewer" node is the `context:`
payload and `args:`, not the Python code.

**Injecting context at runtime** (without editing YAML) uses the same
`ContextInjection` type via `context_payloads`:

```python
from dag_schema import ContextInjection, compile_dag

compiled = compile_dag(
    dag,
    context_payloads={
        "planner": [ContextInjection(file="soul.md", role="soul", optional=True)],
    },
)
```

See [`dag_schema.md` §4 and §8a.3](dag_schema.md#4-node-arguments-and-context-injection).

---

## 7. UI metadata vs runtime metadata

**Execution metadata** and **UI layout metadata** are kept strictly separate so
that moving a node on a canvas can never change runtime behaviour.

| lives in | example keys | executed? |
|----------|--------------|-----------|
| `graph`, `nodes[].verb/custom/args/context/retry/timeout`, `edges`, `conditionals`, `terminal_states` | `checkpointer`, `interactive`, `condition`, `routes` | **yes** |
| top-level `layout` | `viewport`, `groups`, `nodes[].x/y`, `edges[].style/color` | **no** |

* `dag_schema.loader.build_dag()` **strips** `layout` before producing the
  normalized `Dag`, so execution semantics cannot depend on coordinates.
* The frontend editor never edits YAML directly. `dag_schema.ui` projects the
  document into a two-block JSON envelope — `execution` (YAML minus `layout`)
  and `layout` (cosmetic only) — and `dag_schema.ui_validation` applies the
  backend save rules. The round trip `YAML → UI JSON → YAML` preserves
  execution semantics exactly.

```python
from dag_schema import (
    build_ui_document, load_ui_document, ui_document_to_yaml_doc,
    default_predicate_registry, orchestrator_custom_nodes,
)

ui = build_ui_document(raw_doc)      # {"execution": {...}, "layout": {...}}
ui.node("planner").layout            # {"x": 560.0, "y": 120.0, ...}
saved = load_ui_document(             # validates the frontend save payload
    ui.to_dict(),
    registry=default_predicate_registry(),
    custom_nodes=orchestrator_custom_nodes(),
)
yaml_doc = ui_document_to_yaml_doc(saved)  # canonical YAML to persist
```

Full JSON shape and validation rules: [`frontend_contract.md`](frontend_contract.md).

---

## 8. Common tasks cheat-sheet

| I want to… | Do this |
|------------|---------|
| add a step that calls an LLM | add a node with `verb: llm_prompt` + a `context:` role prompt |
| give a node the task brief / memory / feedback | add `state_key:` context entries |
| branch on review outcome | add a `conditionals:` entry with `condition: review_outcome` |
| loop back for a retry | add a route back to the earlier node and set `graph.metadata.allow_cycles: true` |
| end the run | route to `__end__` or list the node in `terminal_states` |
| move a node on the canvas | edit only the `layout:` block |
| validate my edit | `python -m dag_schema.migration.cli check pipelines/orchestrator.yaml` |

---

## 9. Where to go next

* [`dag_schema.md`](dag_schema.md) — full field reference, execution contract,
  compiler, validation errors.
* [`frontend_contract.md`](frontend_contract.md) — UI JSON shape and save rules.
* [`migration/llm_conversion_prompt.md`](migration/llm_conversion_prompt.md) —
  the one-time LLM-assisted conversion process.
* [`migration/verbs.md`](migration/verbs.md) — the minimal verb set derived from
  the legacy graph.
