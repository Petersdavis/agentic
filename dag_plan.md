# YAML DAG Migration Task Plan

This plan breaks the migration into work items another agent can execute.

## Scope and approach

- Use a YAML DAG as the canonical pipeline definition.
- Do **not** build a legacy exporter from the current codebase.
- Instead, use an LLM-assisted conversion step to translate the existing code-defined workflow into the initial YAML schema.
- Remove redundant code as soon as the new YAML/compiler path is validated.
- Prefer **generic nodes** over 1:1 migration of every current node.
- Support a small set of custom verbs/nodes for things like memory, SQL interaction, workspace actions, review, and task execution.
- Allow generic nodes to receive extra context such as `soul.md`, `skills.md`, prompt text, and other node-specific payloads.

## Task 1 — Define the YAML DAG schema
**Goal:** Specify the canonical pipeline format for execution and editing.

**Work:**
- Define YAML structure for:
  - graph metadata
  - schema version
  - entrypoint
  - nodes
  - edges
  - conditional transitions
  - terminal states
  - node arguments / context injection
  - retry / timeout metadata
- Define how generic nodes declare their verb, e.g. `llm_prompt`, `memory_lookup`, `sql_query`, `workspace_edit`, `review`, `route`.
- Define how custom execution nodes are represented when generic verbs are not enough.
- Decide how to represent conditional routing:
  - named predicate references, or
  - small expression strings
- Keep UI layout metadata separate from execution metadata.

**Acceptance criteria:**
- A sample YAML file can describe the current orchestrator flow.
- The schema supports generic nodes plus a few custom verbs.
- Schema versioning is explicit.

## Task 2 — Define the node model and execution contract
**Goal:** Make nodes generic, configurable, and reusable.

**Work:**
- Define a small set of node verbs that the runtime understands.
- Support extra context injection for nodes, such as:
  - `soul.md`
  - `skills.md`
  - prompt templates
  - free-form context blocks
- Define inputs and outputs for each verb.
- Define how custom nodes are registered when a built-in verb is not sufficient.
- Decide which current specialized nodes should remain custom instead of being forced into generic form.

**Acceptance criteria:**
- A node can be described without hard-coding a dedicated Python function for every current use case.
- Node input/output requirements are documented and testable.

## Task 3 — Build a YAML parser and validator
**Goal:** Read YAML into a normalized in-memory DAG model.

**Work:**
- Add loader for YAML files.
- Validate required fields, node IDs, edge targets, and entrypoint.
- Normalize graph into a canonical Python structure.
- Add error handling for missing nodes, duplicate IDs, cycles, and unknown conditions.
- Validate that generic node verbs are supported.

**Acceptance criteria:**
- Valid YAML loads successfully.
- Invalid YAML produces actionable errors.
- Unknown verbs or broken references are rejected early.

## Task 4 — Build the DAG compiler
**Goal:** Compile YAML DAG into a LangGraph `StateGraph`.

**Work:**
- Replace direct node/edge declarations in [`create_orchestrator_graph()`](.shared_orchestrator/graph.py:157).
- Add compiler that reads the parsed DAG and emits:
  - `add_node`
  - `add_edge`
  - `add_conditional_edges`
  - `set_entry_point`
- Preserve checkpointer behavior.
- Preserve interactive vs non-interactive execution.
- Ensure the compiler can attach generic node context payloads.

**Acceptance criteria:**
- Current workflow can be recreated from YAML.
- Runtime behavior remains stable under the compiled graph path.

## Task 5 — Move routing rules into declarative conditions
**Goal:** Remove graph-specific branching from hard-coded Python helpers.

**Work:**
- Convert routing logic from [`should_continue_reviewer()`](.shared_orchestrator/graph.py:139), [`should_continue_planner()`](.shared_orchestrator/graph.py:145), and [`should_continue_groomer_review()`](.shared_orchestrator/graph.py:152) into named conditions or a predicate registry.
- Support a small, explicit routing API.
- Keep predicates testable in isolation.

**Acceptance criteria:**
- Conditional edges are expressed in the YAML pipeline or a small routing registry.
- Predicate evaluation is deterministic and unit-tested.

## Task 6 — Replace legacy node assumptions with generic verbs
**Goal:** Reduce migration cost by avoiding a 1:1 rewrite of every existing node.

**Work:**
- Identify which current nodes can be replaced by generic verbs.
- Keep only truly special-purpose nodes as custom implementations.
- Remove or simplify redundant node-specific code where the generic node covers the same behavior.
- Refactor prompt/context handling so generic nodes can ingest extra files or blobs.

**Acceptance criteria:**
- The system supports fewer, more reusable node types.
- Redundant legacy node code is removed after the new path is validated.

## Task 7 — Convert the existing workflow into YAML with LLM assistance
**Goal:** Bootstrap the initial pipeline definition without writing a full exporter.

**Work:**
- Create a prompt/process that has an LLM convert the current Python workflow into the YAML schema.
- Review the generated YAML manually or with validation.
- Use the validator to enforce correctness.
- Treat this as a one-time migration aid, not a permanent exporter.

**Acceptance criteria:**
- A valid initial YAML file exists for the current workflow.
- No code exporter is required in the final design.

## Task 8 — Add parity and regression tests
**Goal:** Prevent behavior drift during migration.

**Work:**
- Add tests for:
  - node registration
  - edge wiring
  - conditional routing
  - entrypoint behavior
  - generic node payload handling
  - custom node execution
- Add malformed schema tests.
- Add behavior regression tests for the migrated path.

**Acceptance criteria:**
- Tests fail if YAML and runtime behavior diverge.
- Invalid schema cases are covered.

## Task 9 — Add a compatibility and cleanup phase
**Goal:** Remove redundant legacy code once the YAML path is stable.

**Work:**
- Add a temporary fallback path if needed during migration.
- Remove dead or duplicated workflow code once parity is confirmed.
- Delete old node wiring that is no longer used.
- Clean up obsolete helpers, condition functions, and hard-coded graph setup.

**Acceptance criteria:**
- The codebase does not keep unused legacy workflow machinery around.
- The YAML/compiler path is the primary implementation.

## Task 10 — Define the frontend-editable contract
**Goal:** Prepare the DAG for a draggable UI.

**Work:**
- Define UI-facing JSON shape derived from the YAML schema.
- Separate execution metadata from layout metadata.
- Support coordinates, grouping, labels, and edge styling.
- Define frontend save format and backend validation rules.

**Acceptance criteria:**
- UI can load, edit, and save a pipeline without losing execution semantics.
- Layout metadata is preserved independently from graph logic.

## Task 11 — Documentation and examples
**Goal:** Make the new system usable by future contributors.

**Work:**
- Document schema fields and examples.
- Document how to add a new generic verb or custom node.
- Document condition syntax.
- Document how extra context injection works.
- Document UI vs runtime metadata separation.

**Acceptance criteria:**
- A new contributor can add or edit a pipeline without reading implementation details first.

## Suggested execution order
1. Define YAML schema
2. Define generic node model and execution contract
3. Build parser/validator
4. Build compiler
5. Move routing rules into declarative conditions
6. Bootstrap the initial YAML with LLM-assisted conversion
7. Add parity tests
8. Add cleanup/compatibility phase
9. Define frontend contract
10. Write docs

## Best initial implementation strategy
- Start by migrating only the orchestrator graph in [`graph.py`](.shared_orchestrator/graph.py:157), not the plan/task dependency system yet.
- Keep the plan DAG in [`validate_and_repair_dependencies()`](.shared_orchestrator/plan_manager.py:157) and [`planner_node_exec()`](.shared_orchestrator/nodes/planner.py:35) separate until the runtime graph migration is stable.
- Use an LLM to translate the existing code path into the first YAML draft, then validate and refine it.

## Estimated breakdown for another agent
- Schema + parser: 1–2 days
- Generic node model + compiler: 2–4 days
- Routing migration + tests: 2–4 days
- LLM-assisted YAML bootstrap + cleanup: 1–3 days
- UI contract groundwork: 2–5 days

**Total:** about **1–2 weeks** for a solid first pass, depending on how much cleanup is done immediately and how many custom node verbs are required.
