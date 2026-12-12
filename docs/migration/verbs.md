# Comparable conditional-routing schemas & the minimal verb set

This note answers the two questions pinned to the YAML migration:

1. **What do comparable conditional-routing schemas look like?** — so we can
   pick one deliberately instead of inventing a bespoke format.
2. **What is the minimal set of verbs needed to reproduce the current
   LangGraph app?** — derived from the actual implementation in
   `.shared_orchestrator/graph.py` (the compiled pipeline) and
   `.shared_orchestrator/main.py` (the CLI entrypoint).

It is the design rationale behind `pipelines/orchestrator.yaml` and the
one-time LLM conversion aid described in
[`llm_conversion_prompt.md`](llm_conversion_prompt.md).

---

## 1. Comparable conditional-routing schemas

Every workflow engine has to answer the same question: *given the current
state, which node runs next?* The schemas below are the mainstream answers.
They differ in **where the decision lives** (in the graph, in a named
function, or in an expression string) and **how the result is mapped to a
target**.

### 1.1 LangGraph (what we run today)

```python
workflow.add_conditional_edges(
    "reviewer",
    should_continue_reviewer,          # state -> route key
    {"approved": "planner", "rejected": "code_writer", "blocked": END},
)
```

* Decision: a **Python callable** returning a route key.
* Mapping: an explicit `path_map` dict from route key → node id.
* Pros: full Python power, type-checked, unit-testable.
* Cons: the graph shape is only visible by reading code; not editable by a UI.

### 1.2 GitHub Actions / Argo Workflows — `when` expressions

```yaml
- id: review
  when: ${{ steps.review.outputs.status == 'APPROVED' }}
```

* Decision: an **expression string** evaluated by the engine.
* Mapping: implicit — the step runs or is skipped; ordering is the graph.
* Pros: declarative, UI-friendly.
* Cons: expressions are a mini-language; no explicit route table, so
  "which node runs next" is spread across many `when:` clauses.

### 1.3 Temporal / Cadence — code-first branching

```python
if review.status == "APPROVED":
    await workflow.execute_activity(plan_next)
elif review.status == "REJECTED":
    await workflow.execute_activity(write_code)
```

* Decision: ordinary `if/elif` in workflow code.
* Mapping: implicit in control flow.
* Pros: no DSL to learn.
* Cons: not data — cannot be validated, diffed or rendered as a graph.

### 1.4 AWS Step Functions — `Choice` state

```json
{ "Type": "Choice",
  "Choices": [ { "Variable": "$.review_status", "StringEquals": "APPROVED", "Next": "Planner" } ],
  "Default": "End" }
```

* Decision: **structured comparison rules** (variable / operator / value).
* Mapping: explicit `Next` per rule plus a `Default`.
* Pros: fully declarative, explicit default, UI-renderable.
* Cons: verbose; only simple comparisons, no arbitrary predicates.

### 1.5 Argo / Tekton `when` + `depends`

* Decision: expression strings on edges.
* Mapping: `depends: "review.Succeeded"` — the DAG is the edge list.
* Pros: simple.
* Cons: no named predicates, no route table, no default fallback.

### 1.6 n8n / Node-RED / ComfyUI — edge conditions

```json
{ "from": "reviewer", "to": "planner", "condition": "{{ $json.review_status === 'APPROVED' }}" }
```

* Decision: expression **on the edge**.
* Mapping: one edge per condition; first match wins.
* Pros: very UI-friendly (drag an edge, type a condition).
* Cons: no shared predicate registry; duplicated logic across edges; no
  explicit default.

### 1.7 Airflow — `BranchPythonOperator`

```python
branch = BranchPythonOperator(task_id="review", python_callable=choose_next)
```

* Decision: a Python callable returning **task id(s)**.
* Mapping: implicit — the returned id is the next task.
* Pros: Python power.
* Cons: not declarative; graph shape hidden in code.

### 1.8 Comparison

| schema | decision lives in | mapping | named predicates | explicit default | UI-editable |
|---|---|---|---|---|---|
| LangGraph `add_conditional_edges` | Python callable | `path_map` dict | ✅ (any callable) | ✅ (`END`) | ❌ |
| GitHub Actions `when` | expression string | implicit | ❌ | ❌ | ✅ |
| Temporal | code `if/elif` | implicit | ✅ | ❌ | ❌ |
| Step Functions `Choice` | structured rules | `Next` + `Default` | ❌ | ✅ | ✅ |
| Argo/Tekton `when` | expression string | `depends` | ❌ | ❌ | ✅ |
| n8n/Node-RED edge condition | expression on edge | per-edge | ❌ | ❌ | ✅ |
| Airflow `BranchPythonOperator` | Python callable | returned id | ✅ | ❌ | ❌ |
| **This schema (`dag_schema`)** | **named predicate *or* expression** | **`routes` dict + `default`** | ✅ | ✅ | ✅ |

### 1.9 The pinned decision

The schema supports **both** representations and auto-detects which one a
`condition` string uses (see `dag_schema.conditions.classify_condition`):

```yaml
conditionals:
  # (a) named predicate reference — recommended for anything non-trivial
  - from: reviewer
    condition: review_outcome
    routes: {approved: planner, rejected: code_writer, blocked: __end__}
    default: __end__

  # (b) small expression string — for simple, local checks
  - from: reviewer
    condition: "review_status == 'APPROVED'"
    routes: {"true": planner, "false": code_writer}
    default: __end__
```

Why both:

* **Named predicates** keep routing logic out of YAML strings, are unit-testable
  in isolation, and cannot be typo'd into a silent no-op (an unknown name is a
  validation error). This is the LangGraph `path_map` model, made declarative.
* **Expression strings** cover the trivial cases (Step Functions / n8n style)
  without forcing a Python function for `x == 'APPROVED'`. They are parsed with
  `ast` and evaluated against a strict allow-list — no attribute access, no
  calls other than `.get`, no lambdas/comprehensions, max 400 chars.
* **`routes` + `default`** give the explicit mapping and fallback that
  Step Functions has and that edge-condition engines (n8n, Argo) lack.

The routing surface is deliberately tiny (`dag_schema.routing`):

| verb / type | purpose |
|---|---|
| `route(condition, state, registry=None)` | evaluate a condition → raw route key |
| `resolve_route(rule, state, registry=None)` | evaluate a `RoutingRule` → target node id / `END` |
| `RoutingRule(source, condition, routes, default=None)` | one conditional transition as data |
| `RoutingTable` | ordered collection of rules keyed by source node |
| `build_routing_table(dag)` | build a `RoutingTable` from a loaded `Dag` |

---

## 2. The current LangGraph app, as facts

`create_orchestrator_graph()` in `.shared_orchestrator/graph.py` is now a thin
wrapper over `dag_schema.compiler.DagCompiler`, which compiles
`pipelines/orchestrator.yaml`. The behaviour it must preserve is:

**Nodes (6)**

| node | kind | what it does |
|---|---|---|
| `groomer` | custom | multi-turn backlog grooming / plan mutation |
| `human_review` | generic `human_review` | pause for operator accept/revise |
| `planner` | custom | select next task + repair deps + provision worktree + memory + skills |
| `code_writer` | generic `workspace_edit` | run coder agent in the worktree, validate |
| `memory_agent` | generic `llm_prompt` | curate `[MEMORY]` candidates from worker output |
| `reviewer` | generic `review` | inspect diff + validation, merge / reject / block |

**Edges (3 unconditional)**

```
groomer      -> human_review
code_writer  -> memory_agent
memory_agent -> reviewer
```

**Conditional transitions (3)**

| from | condition | routes |
|---|---|---|
| `human_review` | `groomer_approved` | `approved → planner`, `rejected → groomer` |
| `planner` | `plan_exhausted` | `exhausted → END`, `has_task → code_writer` |
| `reviewer` | `review_outcome` | `approved → planner`, `rejected → code_writer`, `blocked → END` (default `END`) |

**Entrypoint:** `groomer`. **Terminal:** `__end__`.
**Bounded cycles:** `human_review → groomer`, `reviewer → code_writer`,
`reviewer → planner` (declared via `graph.metadata.allow_cycles: true`).

**Runtime services the nodes need** (from `OrchestratorEngine`): LLM, plan
store / SQLite store, memory subsystem, workspace manager, reviewer, telemetry,
human interrupt (interactive only), skills inference.

---

## 3. Minimal verb set

A verb is the *reusable behaviour* a node performs. The rule is: **prefer a
generic verb; keep a node custom only when its behaviour is a multi-step
transition that would lose atomicity if split.**

Derived from the six nodes above, the minimal set is **six generic verbs plus
two custom nodes**:

| verb | replaces | why it is a verb (not a custom node) |
|---|---|---|
| `llm_prompt` | `memory_agent` | render a prompt from `context:` + call an LLM — the only difference between "curator" and any future prompt node is the context payload |
| `workspace_edit` | `code_writer` | provision/mutate/commit an ephemeral worktree; prompt arrives via `context:` |
| `review` | `reviewer` | inspect diff + validation, decide APPROVED/REJECTED/BLOCKED |
| `human_review` | `human_review` | human-in-the-loop interrupt (auto-approves when non-interactive) |
| `memory_lookup` | *(planner's memory step)* | retrieve memories for the current task into state |
| `skill_lookup` | *(planner's skills step)* | infer curated skills for the current task into state |

Plus two verbs that are **in the catalogue but not used by the current
pipeline** — they exist because the migration plan explicitly calls for
"memory, SQL interaction, workspace actions, review, and task execution":

| verb | purpose |
|---|---|
| `sql_query` | run a read/write statement against the orchestrator SQLite store |
| `route` | pure routing node with no side effects (useful for explicit branch points) |

**Custom nodes (2)** — genuinely special-purpose, kept out of the verb set:

| custom node | why it stays custom |
|---|---|
| `groomer` | plan-mutation workflow: read plan → propose decompositions → write report → loop on human feedback. Not a single prompt or query. |
| `planner` | atomic "select task + repair deps + provision worktree + retrieve memory + infer skills" transition. Splitting it into `sql_query` + `workspace_edit` + `memory_lookup` would break atomicity. |

### 3.1 Why not fewer verbs?

* Collapsing `workspace_edit` and `review` into `llm_prompt` would lose the
  worktree lifecycle (provision → edit → diff → validate → commit) and the
  circuit-breaker semantics (`attempt_count`, `BLOCKED` after 3 attempts).
* Collapsing `human_review` into `llm_prompt` would lose the LangGraph
  `interrupt()` pause/resume contract.
* Collapsing `memory_lookup` / `skill_lookup` into `sql_query` would leak the
  vector-store and skill-inference details into YAML.

### 3.2 Why not more verbs?

* `code_writer`, `reviewer` and `memory_agent` were three separate Python
  functions with three bespoke prompt builders. They are now one verb each,
  configured entirely by `context:` and `args:` — no per-node Python.
* Anything that needs a new *shape* of side effect (not just a new prompt)
  should be a **custom node**, not a new verb. Verbs are a small closed set on
  purpose: every verb is a contract the runtime must implement and test.

### 3.3 Verb contract summary

| verb | required `args` | inputs (state) | outputs (state) |
|---|---|---|---|
| `llm_prompt` | `role` | `current_task`, `memory_context`, `feedback` | `logs` (+ `output_state_key`) |
| `memory_lookup` | – | `current_task` | `retrieved_memories`, `memory_context` |
| `sql_query` | `statement` | – | `logs` (+ `output_state_key`) |
| `workspace_edit` | – | `current_task_id`, `current_task`, `workspace_path`, `feedback` | `diff`, `validation_output`, `attempt_count` |
| `review` | – | `diff`, `validation_output`, `attempt_count` | `review_status`, `feedback`, `attempt_count` |
| `route` | – | – | – |
| `human_review` | – | `grooming_report` | `groomer_approved`, `groomer_feedback` |
| `skill_lookup` | – | `current_task` | `suggested_skills` |

The machine-readable version is `dag_schema.verbs.verb_catalogue()`; the
validator enforces it (`unknown verb`, `verb 'x' requires arg 'y'`).

---

## 4. What `main.py` adds (and why it is *not* a verb)

`main.py` is the CLI entrypoint: it parses args (`project`, `--db`, `--image`,
`--plan`, `--non-interactive`), resolves/selects a project, initialises
telemetry, and then invokes the compiled graph. It contains **no graph
wiring** — it only supplies the runtime services (`interactive`, `db_path`,
`workspace_manager`, ...) that the verbs consume.

So the minimal verb set is derived from the *graph*, not the CLI. The CLI's
only influence on the schema is the `graph.interactive` flag and the
`checkpointer` mode, both of which are already first-class YAML fields.
