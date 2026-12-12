# Frontend-editable DAG contract (UI schema v1)

This document defines the JSON contract a drag-and-drop pipeline editor uses to
**load, edit and save** a pipeline without losing execution semantics. It is
implemented by three modules in `.shared_orchestrator/dag_schema/`:

| module | responsibility |
|---|---|
| `ui.py` | project a YAML document into the UI JSON shape and back |
| `ui_validation.py` | backend validation rules for the frontend save format |
| `ui_verbs.py` | the minimal control-flow verb surface derived from the pipeline |

The canonical pipeline format is still the YAML document described in
[`dag_schema.md`](dag_schema.md). The UI JSON is a *projection* of it.

---

## 1. Two blocks, never mixed

```json
{
  "ui_schema_version": 1,
  "schema_version": 1,
  "execution": { "...": "the YAML document minus `layout`" },
  "layout":    { "...": "cosmetic metadata only" }
}
```

* **`execution`** — graph metadata, entrypoint, nodes, edges, conditionals and
  terminal states. It is byte-for-byte the YAML execution payload, so saving it
  back reproduces the same runtime behaviour.
* **`layout`** — node coordinates/sizes, visual groups, node and edge labels,
  edge styling, viewport and editor bookkeeping. The runtime never reads it
  (`dag_schema.loader.build_dag()` strips it).

The separation is enforced in both directions:

* `layout` may not appear inside `execution` (parser error + validation error);
* `execution` keys (`verb`, `args`, `custom`, `condition`, ...) never appear in
  `layout` entries;
* moving a node on the canvas changes only `layout`, never `execution`.

---

## 2. `execution` block

Identical to the YAML top level minus `layout`:

| key | type | notes |
|---|---|---|
| `schema_version` | int | pipeline schema version (`1`) |
| `graph` | object | execution metadata (`id`, `name`, `state_schema`, `checkpointer`, `interactive`, `metadata`, ...) |
| `entrypoint` | string | node id the run starts at |
| `nodes` | array | node definitions (`id`, `verb` **or** `custom`, `label`, `description`, `args`, `context`, `retry`, `timeout`, `terminal`, `metadata`) |
| `edges` | array | unconditional transitions (`from`, `to`, `label`) |
| `conditionals` | array | conditional transitions (`from`, `condition`, `routes`, `default`) |
| `terminal_states` | array | node ids that end the run |

See [`dag_schema.md`](dag_schema.md) for the full field reference.

---

## 3. `layout` block

```json
{
  "viewport": {"x": 0, "y": 0, "zoom": 1.0},
  "groups": {
    "grooming": {"id": "grooming", "label": "Backlog grooming",
                 "color": "#f5c542", "collapsed": false, "parent": null}
  },
  "nodes": {
    "groomer": {"x": 80, "y": 120, "width": null, "height": null,
                "group": "grooming", "collapsed": false, "color": null}
  },
  "edges": [
    {"from": "reviewer", "to": "code_writer", "style": "dashed",
     "color": "#d9534f", "width": null, "label_position": null,
     "waypoints": [[900, 200], [900, 320]]}
  ],
  "metadata": {"editor": "dag-editor", "revision": 2}
}
```

### Coordinates

`nodes.<id>.x` / `.y` are finite numbers (canvas units). `width` / `height` are
optional and must be positive when present. Nodes without a layout entry are
**auto-placed** left-to-right (`80 + 240 * index`, `y = 120`) so a pipeline
authored in YAML still opens in the editor.

### Grouping

`groups.<id>` declares a visual group (`label`, `color`, `collapsed`,
`parent`). `nodes.<id>.group` must reference a declared group. `parent` must
reference a declared group and must not create a cycle.

### Labels

* **Node labels** live in `execution.nodes[].label` (they are execution
  metadata, shown in the editor and in logs).
* **Edge labels** live in `layout.edges[].label_position` (`start` / `middle` /
  `end`). The *text* of a conditional edge label is the route key, which is
  execution metadata (`conditionals[].routes`).

### Edge styling

`style` ∈ `solid` | `dashed` | `dotted`; `color` is any CSS colour string;
`width` is a positive number; `waypoints` is a list of `[x, y]` pairs.

---

## 4. Derived node/edge views

`UiDocument.nodes()` and `UiDocument.edges()` return flattened views for the
editor:

```python
ui.node("reviewer").kind          # "generic"
ui.node("reviewer").verb          # "review"
ui.node("groomer").kind           # "custom"
ui.node("groomer").custom         # "groomer"
ui.node("code_writer").context_roles  # ("system_prompt", "instructions", "memory", "feedback")
ui.node("planner").layout         # {"x": 560.0, "y": 120.0, "group": "execution", ...}
```

Conditional transitions are flattened into one `UiEdge` per route (plus one for
`default`), so each branch can be drawn and styled independently:

```python
[(e.source, e.target, e.kind, e.label) for e in ui.edges()]
# ('groomer', 'human_review', 'edge', None)
# ('human_review', 'planner', 'conditional', 'approved')
# ('reviewer', '__end__', 'conditional', 'blocked')
# ('reviewer', '__end__', 'conditional', 'default')
```

---

## 5. Save format

The frontend saves the **same document** it loaded. The backend:

1. `parse_ui_document(payload)` — normalizes the envelope, splits `execution`
   from `layout`, drops stale layout entries, auto-places missing nodes;
2. `validate_ui_document(payload, registry=..., custom_nodes=..., allow_cycles=...)`
   — applies the rules in §6 and returns a `UiValidationResult`;
3. `ui_document_to_yaml_doc(result.document)` — produces the canonical YAML
   mapping (sparse layout block) to persist.

```python
from dag_schema import (
    build_ui_document, load_ui_document, ui_document_to_yaml_doc,
    default_predicate_registry, orchestrator_custom_nodes,
)

ui = build_ui_document(yaml.safe_load(open("pipelines/orchestrator.yaml")))
payload = ui.to_dict()                      # -> send to the browser

# ... the editor mutates payload["layout"] and posts it back ...

saved = load_ui_document(
    payload,
    registry=default_predicate_registry(),
    custom_nodes=orchestrator_custom_nodes(),
)
yaml_doc = ui_document_to_yaml_doc(saved)   # -> write back to YAML
```

The round trip `YAML -> UI JSON -> YAML` preserves execution semantics exactly
(`build_dag(before).to_dict() == build_dag(after).to_dict()`).

---

## 6. Backend validation rules

### Errors (the save is rejected)

| rule | example message |
|---|---|
| payload must be a mapping | `$: expected a mapping at the document root` |
| unknown top-level UI keys | `$: unknown top-level UI keys ['surprise']` |
| unknown `execution` keys | `$: unknown execution keys ['layout']` |
| unsupported `ui_schema_version` | `$: unsupported ui_schema_version 99` |
| empty `execution` block | `$.execution: execution block is empty` |
| `layout` inside `execution` | `$.execution.layout: layout metadata must not appear inside the execution block` |
| execution block fails the DAG validator | `$.execution.nodes[1].verb: unknown verb 'teleport'` |
| non-numeric / non-finite coordinate | `$.layout.nodes.groomer.x: expected a finite number, got 'left'` |
| non-positive size / edge width / zoom | `$.layout.nodes.groomer.width: expected a positive number` |
| unknown group reference | `$.layout.nodes.planner.group: unknown group 'nope'` |
| unknown / cyclic group parent | `$.layout.groups.grooming: group parent chain contains a cycle` |
| unknown edge style | `$.layout.edges[0].style: unknown edge style 'wavy'` |
| unknown label position | `$.layout.edges[0].label_position: unknown label position 'top'` |
| malformed waypoint | `$.layout.edges[0].waypoints[1]: expected an [x, y] pair` |
| edge layout without endpoints | `$.layout.edges[3]: edge layout requires 'from' and 'to'` |

Execution errors are delegated to `dag_schema.validator.validate_dag_document`,
so unknown verbs, unknown custom nodes, missing required args, broken edge
targets, unknown conditions and cycles are all rejected with the same messages
as a YAML load — just prefixed with `$.execution`.

### Warnings (the save succeeds)

| rule | effect |
|---|---|
| layout entry for a node that no longer exists | dropped on save |
| node without a layout entry | auto-placed on save |
| edge layout referencing an unknown node | dropped on save |
| duplicate edge layout for the same `(from, to)` | first entry wins |

---

## 7. Minimal control-flow verb surface

The runtime in `.shared_orchestrator/main.py` + `graph.py` only ever does five
things to a run. `dag_schema.ui_verbs` names them and *derives* which ones a
pipeline uses:

| verb | meaning | derived from |
|---|---|---|
| `advance` | unconditional transition | `edges:` entries |
| `branch` | conditional transition | `conditionals:` entries |
| `pause` | human-in-the-loop interrupt | a node with verb `human_review`, or `timeout.on_timeout` |
| `halt` | terminal transition | an edge/route whose target is `__end__` |
| `retry` | bounded re-entry (circuit breaker) | `retry.max_attempts > 1` or `retry.on_exhausted` |

```python
from dag_schema import derive_control_verbs, validate_control_verbs

report = derive_control_verbs(yaml.safe_load(open("pipelines/orchestrator.yaml")))
report.verbs()                 # ('advance', 'branch', 'halt', 'pause', 'retry')
report.locations("pause")      # ('nodes[human_review]', 'nodes[human_review].timeout')
report.locations("retry")      # ('nodes[planner].retry', 'nodes[code_writer].retry', ...)
validate_control_verbs(doc)    # () when the control-flow surface is well formed
```

`validate_control_verbs` rejects:

* an `edges:` entry that declares a `condition` or `routes` (use `branch`);
* a `conditionals:` entry without a condition or without routes;
* a `retry` block with `max_attempts < 1`;
* a `timeout.on_timeout` route on a node that is not a `pause` node.

Everything else the orchestrator does (LLM calls, SQL, workspace edits, memory
lookups, review) is *node behaviour* and is covered by the generic verbs in
[`dag_schema.md`](dag_schema.md#8a-node-model-and-execution-contract).

---

## 8. Python API summary

```python
from dag_schema import (
    # projection
    build_ui_document, ui_document_from_dag, ui_document_to_yaml_doc,
    parse_ui_document, UiDocument, UiNode, UiEdge, UiContractError,
    UI_SCHEMA_VERSION, EDGE_STYLES, EDGE_LABEL_POSITIONS,
    # save + validation
    validate_ui_document, load_ui_document, UiValidationResult, UiValidationError,
    # control verbs
    CONTROL_VERBS, control_verb_catalogue, derive_control_verbs,
    validate_control_verbs, is_control_verb, ControlVerbReport,
)
```
