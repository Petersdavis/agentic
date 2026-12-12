# YAML DAG Schema (v1)

The canonical pipeline format for the agentic orchestrator is a single YAML
document. It is parsed and validated by the `dag_schema` package in
`.shared_orchestrator/dag_schema/` and (in later tasks) compiled into a
LangGraph `StateGraph`.

A complete, working example that reproduces the current orchestrator flow lives
at [`pipelines/orchestrator.yaml`](../pipelines/orchestrator.yaml).

---

## 1. Document shape

```yaml
schema_version: 1          # required, integer, currently only 1
graph: {...}               # required, execution metadata
entrypoint: groomer        # required, node id
nodes: [...]               # required, list of node definitions
edges: [...]               # optional, unconditional transitions
conditionals: [...]        # optional, conditional transitions
terminal_states: [...]     # optional, node ids that end the run
layout: {...}              # optional, UI-only metadata (never executed)
```

Unknown keys at any level are rejected by the validator, so typos fail loudly
instead of being silently ignored.

### `schema_version`

Explicit and required. `dag_schema.types.SUPPORTED_SCHEMA_VERSIONS` lists the
versions the runtime understands (`(1,)` today). Loading a document with an
unsupported version is a validation error.

### `graph` — execution metadata

| key            | type    | default        | meaning |
|----------------|---------|----------------|---------|
| `id`           | string  | `pipeline`     | stable pipeline identifier |
| `name`         | string  | –              | human-readable name |
| `description`  | string  | –              | free-form description |
| `version`      | string  | –              | pipeline revision (independent of `schema_version`) |
| `owner`        | string  | –              | owning role/team |
| `tags`         | list    | `[]`           | searchable tags |
| `state_schema` | string  | `AgentState`   | runtime state TypedDict name |
| `checkpointer` | string  | `memory`       | `memory` \| `none` \| `sqlite` |
| `interactive`  | bool    | `false`        | enables human-in-the-loop interrupts |
| `metadata`     | mapping | `{}`           | escape hatch for runtime flags |

`graph.metadata.allow_cycles: true` opts a pipeline into *bounded* loops (see
§6). Without it, any cycle in the execution graph is a hard validation error.

---

## 2. Nodes

Every node declares **exactly one** of `verb` (generic) or `custom` (escape
hatch).

```yaml
- id: code_writer            # required, unique, not "__end__"/"__start__"
  verb: workspace_edit       # generic verb (mutually exclusive with `custom`)
  label: Code Writer         # optional display label
  description: ...           # optional
  args: {...}                # verb-specific arguments (validated per verb)
  context: [...]             # extra context injection (see §4)
  retry: {...}               # retry metadata (see §5)
  timeout: {...}             # timeout metadata (see §5)
  terminal: false            # optional; marks the node as a terminal state
  metadata: {...}            # free-form, ignored by the runtime
```

### 2.1 Generic verbs

A verb is the reusable behaviour a node performs. The runtime understands a
small closed set; anything else must be a custom node.

| verb             | purpose | required `args` | optional `args` |
|------------------|---------|-----------------|-----------------|
| `llm_prompt`     | render a prompt (role + injected context) and call an LLM | `role` | `prompt_template`, `temperature`, `max_tokens`, `output_state_key`, `tools`, `state_inputs`, `curate_memories`, `source_state_key`, `project` |
| `memory_lookup`  | retrieve relevant memories for the current task into state | – | `top_k`, `min_similarity`, `project`, `output_state_key` |
| `sql_query`      | run a SQL statement against the orchestrator SQLite store | `statement` | `mode` (`read`/`write`), `params`, `output_state_key` |
| `workspace_edit` | provision / mutate / commit an ephemeral git worktree | – | `validation_runner`, `commit_message`, `preserve_on_failure`, `prompt_template`, `state_inputs` |
| `review`         | inspect diff + validation output, decide APPROVED/REJECTED/BLOCKED | – | `max_attempts`, `on_blocked`, `prompt_template`, `state_inputs` |
| `route`          | pure routing node, no side effects | – | – |
| `human_review`   | human-in-the-loop interrupt | – | `report_state_key`, `approve_state_key` |
| `skill_lookup`   | infer curated skills for the current task into state | – | `skills_dir`, `output_state_key` |

Two optional args deserve a note because they are how a *single* generic verb
covers several legacy nodes:

* **`state_inputs`** — a list of state keys (or `{"label": "state_key"}` pairs)
  whose values are appended to the rendered prompt as labelled context blocks.
  This is how `code_writer` and `reviewer` receive the task brief without a
  dedicated Python prompt builder.
* **`curate_memories` / `source_state_key`** — when `curate_memories: true`,
  `llm_prompt` parses `[MEMORY]` candidates out of the state key named by
  `source_state_key` (default `validation_output`) and reconciles them against
  the memory store. This is what lets the `memory_agent` node be a plain
  `llm_prompt` instead of a bespoke custom node.

The machine-readable contract (inputs, outputs, required/optional args) is
exposed by `dag_schema.verbs.verb_catalogue()` and enforced by the validator:
unknown verbs and unknown/missing `args` keys are rejected.

### 2.2 Custom nodes

When no generic verb fits, a node names a registered custom implementation:

```yaml
- id: planner
  custom: planner            # key in the custom-node registry
  args:
    plan_id: "${plan_id}"
```

The registry maps the YAML name to a callable (dotted import path or a
runtime-registered function) via `dag_schema.verbs.CustomNodeSpec`:

```python
CustomNodeSpec(
    name="planner",
    callable_path="nodes.planner:planner_node_exec",
    inputs=("tasks", "target_task_ids"),
    outputs=("current_task_id", "workspace_path"),
)
```

When the loader is given `custom_nodes=...`, unknown `custom:` references are
rejected at validation time. Custom nodes are the intended home for
special-purpose logic (backlog grooming, task selection, memory curation) that
would otherwise be forced into an awkward generic shape.

---

## 3. Edges and conditional transitions

### 3.1 Unconditional edges

```yaml
edges:
  - from: code_writer
    to: memory_agent
  - from: memory_agent
    to: reviewer
```

`to` may be `END` / `end` / `__end__` to terminate the run.

### 3.2 Conditional transitions — the pinned decision

**Decision: the schema supports *both* named predicate references and small
expression strings, and auto-detects which one is used.**

```yaml
conditionals:
  # (a) named predicate reference
  - from: human_review
    condition: groomer_approved
    routes:
      approved: planner
      rejected: groomer

  # (b) small expression string
  - from: reviewer
    condition: "review_status == 'APPROVED'"
    routes:
      "true": planner
      "false": code_writer
    default: __end__

  # (c) named predicate mirroring should_continue_reviewer() exactly
  #     (APPROVED -> planner, REJECTED -> code_writer, BLOCKED -> END)
  - from: reviewer
    condition: review_outcome
    routes:
      approved: planner
      rejected: code_writer
      blocked: __end__
    default: __end__
```

Detection rule (`dag_schema.conditions.classify_condition`): a condition is a
**named predicate** when it matches `^[A-Za-z_][A-Za-z0-9_]*$` and is not a
reserved literal (`true`/`false`/`none`). Everything else is parsed as an
**expression**.

#### Named predicates (recommended for anything non-trivial)

Predicates are plain `state -> route_key` callables registered in a
`PredicateRegistry`. They are unit-testable in isolation, cannot be typo'd into
a silent no-op (unknown names are validation errors), and keep routing logic
out of YAML strings.

The default registry mirrors the current orchestrator helpers:

| predicate          | mirrors | route keys |
|--------------------|---------|------------|
| `review_approved`  | `should_continue_reviewer()` | `approved` / `not_approved` |
| `review_rejected`  | `should_continue_reviewer()` | `rejected` / `not_rejected` |
| `review_blocked`   | `should_continue_reviewer()` | `blocked` / `not_blocked` |
| `review_outcome`   | `should_continue_reviewer()` | `approved` / `rejected` / `blocked` |
| `has_current_task` | `should_continue_planner()`  | `has_task` / `no_task` |
| `plan_exhausted`   | `should_continue_planner()`  | `exhausted` / `has_task` |
| `groomer_approved` | `should_continue_groomer_review()` | `approved` / `rejected` |

#### Expression strings (for simple, local checks)

Expressions are parsed with `ast` and evaluated against the state dict with a
strict allow-list:

* allowed: comparisons (`==`, `!=`, `<`, `<=`, `>`, `>=`, `in`, `not in`,
  `is`, `is not`), boolean ops (`and`, `or`, `not`), literals, tuples/lists/sets,
  bare state names, and `state.get(key[, default])`.
* rejected: attribute access other than `.get`, any other call, lambdas,
  comprehensions, imports, and expressions longer than 400 characters.

Expression conditions return the route keys `"true"` / `"false"`.

#### Route resolution

`routes` maps a route key to a target node id (or `END`). Route keys are
normalized (`True`/`"yes"` → `"true"`, `False`/`"no"` → `"false"`). If a
predicate returns a key that is not in `routes`, the transition's `default`
target is used; if there is no `default`, the run ends.

#### The routing API (`dag_schema.routing`)

Routing is exposed through a deliberately small, explicit verb surface so it
can be used and tested without building a graph:

| verb / type        | purpose |
|--------------------|---------|
| `route(condition, state, registry=None)` | evaluate a condition → raw route key |
| `resolve_route(rule, state, registry=None)` | evaluate a `RoutingRule` → target node id / `END` |
| `RoutingRule(source, condition, routes, default=None)` | one conditional transition as data |
| `RoutingTable`     | ordered collection of rules keyed by source node |
| `build_routing_table(dag)` | build a `RoutingTable` from a loaded `Dag` |

```python
from dag_schema import default_predicate_registry, load_dag
from dag_schema.routing import build_routing_table, route, resolve_route, RoutingRule

registry = default_predicate_registry()

# Lowest-level verb: evaluate a condition to a route key.
route("review_outcome", {"review_status": "APPROVED"}, registry)   # -> "approved"

# Resolve a rule to a concrete target.
rule = RoutingRule(
    source="reviewer",
    condition="review_outcome",
    routes={"approved": "planner", "rejected": "code_writer", "blocked": "__end__"},
)
resolve_route(rule, {"review_status": "REJECTED"}, registry)       # -> "code_writer"

# The whole pipeline's routing, as data.
table = build_routing_table(load_dag("pipelines/orchestrator.yaml"))
table.resolve("planner", {"current_task_id": "t1"}, registry)      # -> "code_writer"
```

`RoutingTable` is the in-memory equivalent of the YAML `conditionals:` block;
the compiler consumes the same rules when wiring `add_conditional_edges`. The
legacy `should_continue_reviewer()` / `should_continue_planner()` /
`should_continue_groomer_review()` helpers in `graph.py` are now thin adapters
that delegate to these declarative rules, so there is a single source of truth
for routing behaviour.

---

## 4. Node arguments and context injection

`args` are verb-specific (validated against the verb contract). `context`
declares extra payloads injected into the node's prompt/execution:

```yaml
context:
  - file: .shared_orchestrator/roles/code-writer.md   # inline a file
    role: system_prompt
  - file: AGENTS.md
    role: instructions
  - text: "Free-form context block"                   # literal text
    role: context
  - state_key: memory_context                         # read from runtime state
    role: memory
    optional: true
  - blob: soul                                        # named runtime payload
    role: soul
    optional: true
```

Exactly one of `file`, `text`, `state_key` or `blob` must be set per entry:

| source      | resolves to |
|-------------|-------------|
| `file`      | the file's contents, read relative to the repo root (`soul.md`, `skills.md`, role prompts, `AGENTS.md`, ...) |
| `text`      | the literal string |
| `state_key` | the value of that key in the runtime state (lists are newline-joined) |
| `blob`      | a named payload from the `context_blobs` service — the escape hatch for handing a generic node an arbitrary file/blob *without editing the YAML* |

`role` labels the payload for the prompt builder (`system_prompt`,
`instructions`, `skill`, `soul`, `memory`, `feedback`, `diff`, `validation`,
`context`); `optional: true` means a missing file/state key/blob is not an
error. This is how `soul.md`, `skills.md`, role prompts, memory blocks and
reviewer feedback reach a node without hard-coding them in Python.

The resolved bundle is a `NodeContext` (see §8a.3) exposing `by_role()`,
`system_blocks()`, `user_blocks()`, `get(label)` and `render()`. A caller can
also append extra entries at compile time via `context_payloads` (§8b.4) — the
same `ContextInjection` type, so `blob`/`file`/`text`/`state_key` all work
there too.

---

## 5. Retry and timeout metadata

```yaml
retry:
  max_attempts: 3          # integer >= 1
  backoff_seconds: 2       # number
  backoff_multiplier: 2.0  # number
  on_exhausted: blocked    # route key taken when retries are exhausted

timeout:
  seconds: 3600            # positive number, required
  on_timeout: abort        # route key taken on timeout
```

Both blocks are optional. `on_exhausted` / `on_timeout` are route keys resolved
against the node's outgoing transitions by the compiler.

---

## 6. Terminal states and cycles

`terminal_states` lists node ids that end the run; `__end__` is always
implicitly terminal and may be used directly as an edge/route target.

The validator rejects cycles in the execution graph by default. Pipelines with
intentional bounded loops (the orchestrator's `reviewer → code_writer` retry and
`human_review → groomer` revision loops) opt in with:

```yaml
graph:
  metadata:
    allow_cycles: true
```

Cycles then become warnings, and the compiler is responsible for enforcing
retry limits at runtime.

---

## 7. UI layout metadata is separate from execution metadata

The optional top-level `layout` block is **cosmetic only**. It is stripped by
`dag_schema.loader.build_dag()` and never appears in the normalized `Dag`, so
execution semantics cannot depend on canvas coordinates.

```yaml
layout:
  viewport: {x: 0, y: 0, zoom: 1.0}
  groups:
    execution: {label: "Task execution", color: "#4c9aff"}
  nodes:
    planner: {x: 560, y: 120, group: execution}
  edges:
    - {from: reviewer, to: code_writer, style: dashed, color: "#d9534f"}
  metadata:
    editor: dag-editor
    revision: 1
```

Helpers in `dag_schema.layout`:

* `extract_layout(doc)` → `Layout` (nodes, edges, groups, viewport, metadata)
* `merge_layout(doc, layout)` → document with the layout re-attached
* `strip_layout(doc)` → document without the layout block
* `layout_for_dag(dag, layout=None)` → layout covering every node (auto-places
  missing nodes left-to-right)

The frontend save format is the same mapping; the backend re-validates the
whole document (including `layout`) before persisting.

### 7a. Frontend-editable JSON contract

A drag-and-drop editor does not edit the YAML directly. `dag_schema.ui`
projects the document into a two-block JSON envelope — `execution` (the YAML
document minus `layout`) and `layout` (cosmetic metadata only) — and
`dag_schema.ui_validation` applies the backend save rules. The round trip
`YAML -> UI JSON -> YAML` preserves execution semantics exactly.

```python
from dag_schema import (
    build_ui_document, load_ui_document, ui_document_to_yaml_doc,
    default_predicate_registry, orchestrator_custom_nodes,
)

ui = build_ui_document(raw_doc)          # {"ui_schema_version", "schema_version",
                                         #  "execution": {...}, "layout": {...}}
ui.node("planner").layout                # {"x": 560.0, "y": 120.0, "group": "execution", ...}
ui.edges()                               # conditionals flattened to one edge per route

saved = load_ui_document(                # validates the frontend save payload
    ui.to_dict(),
    registry=default_predicate_registry(),
    custom_nodes=orchestrator_custom_nodes(),
)
yaml_doc = ui_document_to_yaml_doc(saved)  # canonical YAML mapping to persist
```

`dag_schema.ui_verbs` names the minimal control-flow verb surface the runtime
actually implements — `advance`, `branch`, `pause`, `halt`, `retry` — and
derives which of them a pipeline uses (`derive_control_verbs`) so the editor
can offer exactly the controls the pipeline needs.

See [`frontend_contract.md`](frontend_contract.md) for the full JSON shape,
the save format and the complete list of backend validation rules.

---

## 8. Python API

```python
from dag_schema import (
    load_dag, load_dag_with_layout, build_dag, validate_dag_document,
    default_predicate_registry, verb_catalogue, evaluate_condition,
)

dag = load_dag("pipelines/orchestrator.yaml", registry=default_predicate_registry())
dag.entrypoint            # "groomer"
dag.node_ids()            # ("groomer", "human_review", ...)
dag.node("reviewer").verb # "review"
dag.conditionals_from("reviewer")[0].routes

dag, layout = load_dag_with_layout("pipelines/orchestrator.yaml")
layout.nodes["planner"].x

result = validate_dag_document(raw_doc, registry=default_predicate_registry())
if not result.ok:
    print(result.format())   # actionable, path-prefixed errors

# Frontend-editable contract (see §7a and docs/frontend_contract.md)
from dag_schema import (
    build_ui_document, load_ui_document, ui_document_to_yaml_doc,
    derive_control_verbs, validate_control_verbs,
)

ui = build_ui_document(raw_doc)
ui.to_dict()["execution"]["entrypoint"]   # "groomer"
ui.node("planner").layout                 # {"x": 560.0, "y": 120.0, ...}
derive_control_verbs(raw_doc).verbs()     # ('advance', 'branch', 'halt', 'pause', 'retry')
```

---

## 8a. Node model and execution contract

The declarative schema above is turned into an *executable* contract by
`dag_schema.contract`. This is the layer that makes nodes generic: a node is
described entirely in YAML and resolved to a handler at runtime — no dedicated
Python function is required per use case.

### 8a.1 The uniform handler signature

Every node — generic verb or custom — executes through one signature:

```python
def handler(invocation: NodeInvocation) -> NodeResult: ...
```

* `NodeInvocation` carries `node_id`, `verb`/`custom`, `args`, the runtime
  `state`, the resolved `context` (`NodeContext`) and injected `services`.
* `NodeResult` carries a `state` `update` mapping, an optional `route` key and
  `logs`. A handler may also return a plain mapping (treated as `update`) or
  `None` (empty update).

### 8a.2 Verb inputs and outputs

Each verb declares the state keys it reads (`inputs`) and writes (`outputs`).
These are exposed by `dag_schema.verbs.verb_catalogue()` and surfaced on every
resolved `NodeContract`:

| verb             | inputs | outputs |
|------------------|--------|---------|
| `llm_prompt`     | `current_task`, `memory_context`, `feedback` | `logs` (+ `args.output_state_key`) |
| `memory_lookup`  | `current_task` | `retrieved_memories`, `memory_context` (or `args.output_state_key`) |
| `sql_query`      | – | `logs` (+ `args.output_state_key`) |
| `workspace_edit` | `current_task_id`, `current_task`, `workspace_path`, `feedback` | `diff`, `validation_output`, `attempt_count` |
| `review`         | `diff`, `validation_output`, `attempt_count` | `review_status`, `feedback`, `attempt_count` |
| `route`          | – | – |
| `human_review`   | `grooming_report` | `groomer_approved`, `groomer_feedback` |
| `skill_lookup`   | `current_task` | `suggested_skills` (or `args.output_state_key`) |

The built-in handlers live in `dag_schema.handlers` and are thin adapters over
injected services (`llm`, `memory`, `store`, `workspace`, `reviewer`,
`interrupt`, `skills`, `telemetry`). When a service is absent they degrade
gracefully (log + empty update) so a pipeline can be validated and dry-run
without a live LLM or database.

### 8a.3 Extra context injection

`dag_schema.context.resolve_context()` turns a node's `context:` entries into a
`NodeContext` bundle. Each entry resolves exactly one source:

* `file:` — inlined relative to the repo root (`soul.md`, `skills.md`, role
  prompts, `AGENTS.md`, ...);
* `text:` — a free-form literal block;
* `state_key:` — read from runtime state (lists are newline-joined).

`role:` labels the payload (`system_prompt`, `instructions`, `skill`, `soul`,
`memory`, `feedback`, `diff`, `validation`, `context`); `optional: true` makes a
missing file/state key resolve to an empty value instead of raising. The bundle
exposes `by_role()`, `system_blocks()`, `user_blocks()`, `get(label)` and
`render()` for prompt builders.

### 8a.4 Registering custom nodes

When no generic verb fits, register a `CustomNodeSpec` and reference it from
YAML with `custom: <name>`:

```python
from dag_schema import build_default_contract, CustomNodeSpec, NodeResult

contract = build_default_contract(repo_root=".")
contract.register_custom_node(
    CustomNodeSpec(name="my_node", callable_path="", inputs=("a",), outputs=("b",)),
    handler=lambda inv: NodeResult(update={"b": inv.state_value("a")}),
)
```

`callable_path` may be a dotted `module:attr` path (imported lazily) or empty
when a handler is supplied directly. `build_default_contract()` pre-registers
the orchestrator's custom nodes (`groomer`, `planner`, `memory_agent`).

### 8a.5 Which nodes stay custom

| node | why it stays custom |
|------|---------------------|
| `groomer` | Plan-mutation workflow (read plan → propose decompositions → report → loop on human feedback); not a single prompt. |
| `planner` | Atomic "select task + repair deps + provision worktree + retrieve memory + infer skills" transition; splitting it would break atomicity. |
| `memory_agent` | Bespoke CREATE/UPDATE/NOOP reconciliation of `[MEMORY]` candidates against the vector store; not a retrieval lookup. |

`human_review`, `code_writer` and `reviewer` are expressed with the generic
verbs `human_review`, `workspace_edit` and `review`.

### 8a.6 Executing a node

```python
from dag_schema import build_default_contract, load_dag, default_predicate_registry

contract = build_default_contract(repo_root=".")
dag = load_dag("pipelines/orchestrator.yaml",
               registry=default_predicate_registry(),
               custom_nodes=contract.custom_nodes, allow_cycles=True)

contract.validate_dag(dag)          # () when every node resolves
node = dag.node("reviewer")
result = contract.execute(node, state)   # -> NodeResult(update=..., logs=...)

# LangGraph adapter: state -> update mapping
fn = contract.as_node_function(node)
```

---

## 8b. The DAG compiler

`dag_schema.compiler` turns a normalized `Dag` into a LangGraph `StateGraph`.
It is the *only* place that emits graph wiring — `create_orchestrator_graph()`
in `.shared_orchestrator/graph.py` no longer declares nodes or edges directly.

### 8b.1 What it emits

For every element of the parsed DAG the compiler emits exactly one LangGraph
verb:

| DAG element | LangGraph call |
|---|---|
| `nodes[]` | `add_node(id, fn)` |
| `entrypoint` | `set_entry_point(id)` |
| `edges[]` | `add_edge(from, to)` |
| `conditionals[]` | `add_conditional_edges(from, router, path_map)` |

Node callables come from the `ExecutionContract` (generic verbs and custom
nodes share one path). Routers evaluate the transition's condition (named
predicate or expression) and return a *route key* that LangGraph resolves
through the path map; an unmatched key falls back to the transition's
`default`, then to `END`.

### 8b.2 Checkpointer behaviour

`DagCompiler.resolve_checkpointer()` preserves the legacy behaviour:

1. an explicit `checkpointer=` argument wins;
2. `graph.checkpointer: none` → no checkpointer;
3. `graph.checkpointer: memory` → a `MemorySaver` **only when interactive**,
   otherwise `None`.

### 8b.3 Interactive vs non-interactive

The interactive flag is threaded into the execution services (`interactive`)
and, when interactive, an `interrupt` service is injected so the
`human_review` verb pauses the graph. In non-interactive mode no `interrupt`
is injected and `human_review` auto-approves — matching the legacy graph.
LangGraph control-flow exceptions (`GraphInterrupt`) are re-raised untouched so
the runtime can pause/resume.

### 8b.4 Generic node context payloads

`context_payloads` maps a node id to extra `ContextInjection` entries that are
appended to the node's declared `context` before execution. This lets a caller
inject `soul.md`, `skills.md`, free-form blocks or state slices without editing
the YAML:

```python
from dag_schema import ContextInjection, compile_dag

compiled = compile_dag(
    dag,
    context_payloads={
        "planner": [ContextInjection(file="soul.md", role="soul", optional=True)],
    },
)
```

The merged bundle is resolved once per invocation and exposed to handlers as
`invocation.context` (and as the `node_context` service).

### 8b.5 Python API

```python
from dag_schema import (
    DagCompiler, compile_dag, compile_orchestrator_graph, CompiledGraph,
)

# Compile an already-loaded Dag
compiled = compile_dag(dag, repo_root=".", interactive=False)
compiled.graph            # the compiled LangGraph app
compiled.nodes            # ("groomer", "human_review", ...)
compiled.edges            # (("groomer", "human_review"), ...)
compiled.conditional_sources()   # ("human_review", "planner", "reviewer")
compiled.checkpointer     # None (non-interactive) or a MemorySaver

# Load + compile the canonical pipeline in one call
compiled = compile_orchestrator_graph(repo_root=".", interactive=True)
```

`CompiledGraph` records the emitted nodes, edges, conditional edges, entrypoint,
checkpointer and context payloads so tests can assert parity with the legacy
wiring without running the graph.

---

## 9. How to add a new generic verb or custom node

**New generic verb** (only when it is genuinely reusable):

1. Add the name + description to `VERB_DESCRIPTIONS` in
   `.shared_orchestrator/dag_schema/verbs.py`.
2. Declare `VERB_REQUIRED_ARGS`, `VERB_OPTIONAL_ARGS`, `VERB_INPUTS` and
   `VERB_OUTPUTS` for it.
3. Implement `handle_<verb>(invocation) -> NodeResult` in
   `.shared_orchestrator/dag_schema/handlers.py` and add it to
   `builtin_handlers()`.
4. Add tests in `tests/test_dag_schema_verbs.py` and
   `tests/test_dag_schema_handlers.py`.

**New custom node** (for special-purpose logic):

1. Register a `CustomNodeSpec(name=..., callable_path=...)` with the runtime
   (`ExecutionContract.register_custom_node`, optionally with a `handler=`).
2. Reference it from YAML with `custom: <name>`.
3. Pass the registry to `load_dag(..., custom_nodes=...)` so unknown names are
   rejected early.

---

## 10. Validation error reference

`validate_dag_document()` returns a `ValidationResult` whose issues carry a
JSON-pointer-ish `path` (e.g. `$.nodes[2].args`, `$.conditionals[0].routes.true`).
Common errors:

| message | cause |
|---|---|
| `required key is missing` | missing `schema_version`/`graph`/`entrypoint`/`nodes` |
| `unsupported schema version N` | `schema_version` not in `SUPPORTED_SCHEMA_VERSIONS` |
| `duplicate node id 'x'` | two nodes share an id |
| `node must declare either 'verb' or 'custom'` | neither set |
| `unknown verb 'x'` | verb not in the catalogue |
| `verb 'x' requires arg 'y'` | missing required `args` key |
| `unknown custom node 'x'` | `custom:` not in the registry |
| `unknown target node 'x'` | edge/route points at a missing node |
| `Unknown predicate 'x'` | named condition not registered |
| `only '.get(...)' calls are allowed` | unsafe expression |
| `execution graph contains a cycle` | cycle without `allow_cycles: true` |
| `layout references unknown node 'x'` | stale UI metadata |

### Warnings (do not block loading)

`validate_dag_document()` also emits non-fatal **warnings** for structural
smells that are usually mistakes but may be intentional during incremental
edits. `build_dag()` / `load_dag()` only raise on *errors*, so warnings never
prevent a document from loading.

| warning | cause |
|---|---|
| `node 'x' is not reachable from entrypoint 'y'` | a declared node can never run |
| `node 'x' has no outgoing edge or route and is not a terminal state` | the run would dead-end at `x` |

A node whose only outgoing transition targets `END`, or that is listed in
`terminal_states` / marked `terminal: true`, is not reported as a dead end.
`dag_schema.reachable_nodes(doc)` returns the set of node ids reachable from
the entrypoint (following both edges and conditional routes).

### Frontend save validation

`validate_ui_document()` (see §7a) reuses the rules above for the `execution`
block — every path is prefixed with `$.execution` — and adds layout rules
(non-numeric coordinates, non-positive sizes, unknown groups, cyclic group
parents, unknown edge styles/label positions, malformed waypoints). Stale
layout entries and missing node placements are warnings, not errors. The full
table lives in [`frontend_contract.md`](frontend_contract.md#6-backend-validation-rules).

---

## 11. One-time LLM-assisted migration aid

`pipelines/orchestrator.yaml` was bootstrapped from the Python workflow with a
**one-time** LLM-assisted conversion. There is deliberately **no permanent
`graph.py → YAML` exporter**: the YAML is the source of truth and is edited by
hand (or by the UI) from here on.

The aid lives in `.shared_orchestrator/dag_schema/migration/` and is *not* part
of the runtime:

| module | purpose |
|---|---|
| `workflow_source` | extract workflow facts (nodes, edges, conditional routes, entrypoint) from `graph.py` with `ast` — the module is parsed, never imported |
| `prompt` | render the LLM conversion prompt from the live schema catalogue + the extracted facts |
| `review` | parse, validate, parity-check and compile-dry-run a candidate YAML |
| `cli` | `python -m dag_schema.migration.cli {prompt,review,check}` |

### 11.1 Process

```bash
# 1. Render the conversion prompt from the current Python workflow.
PYTHONPATH=.shared_orchestrator python -m dag_schema.migration.cli prompt \
    --out /tmp/orchestrator_conversion_prompt.md

# 2. Paste the prompt into an LLM and save the reply verbatim.
$EDITOR /tmp/orchestrator.candidate.yaml

# 3. Review: parse + validate + parity + compile dry run.
PYTHONPATH=.shared_orchestrator python -m dag_schema.migration.cli review \
    --candidate /tmp/orchestrator.candidate.yaml

# 4. Validate an existing pipeline without a parity check.
PYTHONPATH=.shared_orchestrator python -m dag_schema.migration.cli check \
    pipelines/orchestrator.yaml
```

`review` exits non-zero when any error is found, so it can gate a commit.

### 11.2 What the review enforces

| check | finding codes |
|---|---|
| YAML parses | `yaml_parse` |
| `validate_dag_document()` has no errors | `schema_error` (warnings → `schema_warning`) |
| nodes / edges / routes / entrypoint match the extracted facts | `missing_node`, `extra_node`, `missing_edge`, `extra_edge`, `route_mismatch`, `entrypoint_mismatch` |
| the document compiles into a LangGraph `StateGraph` with a stub contract | `compile_error` |

The LLM output is never trusted: it must pass all four checks. The full
process, including the manual review checklist, is documented in
[`docs/migration/llm_conversion_prompt.md`](migration/llm_conversion_prompt.md);
the comparable conditional-routing schemas and the minimal verb set derived
from the current graph are in [`docs/migration/verbs.md`](migration/verbs.md).

### 11.3 Python API

```python
from dag_schema.migration import (
    extract_workflow_facts, build_conversion_prompt, review_candidate,
)

facts = extract_workflow_facts(".shared_orchestrator/graph.py", repo_root=".")
prompt = build_conversion_prompt(facts)          # deterministic
report = review_candidate("pipelines/orchestrator.yaml", facts=facts)
assert report.ok, report.format()
```
