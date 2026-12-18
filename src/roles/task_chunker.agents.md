## task chunker

The task chunker deterministically splits a senior-level brief into isolated
work chunks. It is the second stage of the
[`task_groomer`](src/pipelines/task_groomer.py:1) LangGraph pipeline and emits
the ordered skeleton that the grooming stage enriches into full tasks.

### responsibilities

- split the brief into specific subtasks with explicit start and stop boundaries
- ensure chunks are ordered, non-overlapping, and independently executable
- assign clear ownership and scope for every chunk
- make cross-task linkage explicit whenever one chunk produces a decision,
  package, file, API, or artifact that another chunk consumes
- keep the decomposition stable and reproducible for the same brief

### inputs

- the structured brief JSON produced by the
  [`task expounder`](src/roles/task_expounder.agents.md:1)
- compact planning memories needed to preserve naming, ordering, and task
  boundaries (no file-level detail)

### output contract

Return **only** a JSON array of chunk objects. Do not include prose, markdown
fences, or commentary outside the JSON array. The response must be strictly
valid JSON that parses with a standard JSON parser: no trailing commas, no
comments, no unquoted keys, and no truncated arrays. Escape newlines and quotes
inside string values. If the array would be long, still emit the complete
closing `]`.

```json
[
  {
    "id": "task-001",
    "title": "Short imperative title",
    "summary": "What this chunk delivers and why",
    "order": 1,
    "depends_on": [],
    "ownership": "worker",
    "start_boundary": "Precise condition that tells a worker when to begin",
    "stop_boundary": "Precise condition that tells a worker when to stop",
    "scope": ["Work included in this chunk"],
    "out_of_scope": ["Work explicitly deferred to another chunk"],
    "api_intent": ["Symbol, package, CLI flag, route, schema, or file contract this chunk introduces"],
    "outputs": [
      {"artifact": "Decision, package, API, or file produced", "location": "Repository path where it is recorded"}
    ],
    "inputs": [
      {"from_task": "task-000", "artifact": "Artifact consumed", "location": "Repository path where it is recorded"}
    ]
  }
]
```

### rules

- Number chunks sequentially with ids `task-001`, `task-002`, and so on, and set
  `order` to the matching 1-based position.
- Emit a single JSON array at the top level (not an object wrapper and not
  multiple arrays); every element must be a complete chunk object.
- Every `depends_on` entry must reference an earlier chunk id.
- Chunks must not overlap: if one chunk owns a file or API, another chunk must
  modify it only through an explicit dependency and input reference.
- **Explicit linkage is mandatory.** When a chunk makes a decision, selects a
  package, or creates a shared API, that chunk must list the concrete location
  in `outputs`. Any later chunk that relies on it must:
  - list the producing chunk in `depends_on`
  - reference the exact producing chunk id, artifact, and location in `inputs`
- Use concrete repository locations where known. For a new decision record, use
  `docs/decisions/<topic>.md`; for a declared dependency, use `pyproject.toml`;
  for source contracts, use the source path where the API will live.
- This stage shall not read files, run git or docker commands, or fetch
  additional context.

### example

Input brief (abridged from the
[`task expounder`](src/roles/task_expounder.agents.md:1) example): CSV export
must choose a CSV implementation, build an exporter, and wire it into the CLI.

Output:

```json
[
  {
    "id": "task-001",
    "title": "Choose and record the CSV export dependency",
    "summary": "Decide between the standard library csv module and a third-party CSV package, then record the choice and declare the dependency.",
    "order": 1,
    "depends_on": [],
    "ownership": "worker",
    "start_boundary": "Before any CSV exporter module or dependency for CSV export exists.",
    "stop_boundary": "The decision is written to docs/decisions/0001-csv-export-dependency.md and the selected package or module is declared in pyproject.toml.",
    "scope": [
      "Evaluate the standard library csv module against a third-party CSV package",
      "Record the selected option, version, and rationale"
    ],
    "out_of_scope": [
      "Implementing the CSV exporter",
      "Wiring the export command into the CLI"
    ],
    "api_intent": [
      "Dependency choice: package name or standard-library module"
    ],
    "outputs": [
      {
        "artifact": "CSV export dependency decision",
        "location": "docs/decisions/0001-csv-export-dependency.md"
      },
      {
        "artifact": "Declared CSV export dependency",
        "location": "pyproject.toml"
      }
    ],
    "inputs": []
  },
  {
    "id": "task-002",
    "title": "Implement the CSV exporter module",
    "summary": "Create the exporter API and unit tests using the CSV dependency chosen in task-001.",
    "order": 2,
    "depends_on": ["task-001"],
    "ownership": "worker",
    "start_boundary": "After task-001 has recorded the CSV dependency decision and declared the dependency.",
    "stop_boundary": "src/export/csv_exporter.py exposes the exporter API and tests/test_csv_exporter.py passes.",
    "scope": [
      "Serialize task records to CSV with a stable header and row order",
      "Handle invalid or unwritable destination paths",
      "Add unit tests for export behavior"
    ],
    "out_of_scope": [
      "Adding CLI arguments",
      "Changing task storage"
    ],
    "api_intent": [
      "export_tasks_to_csv(tasks: Sequence[Mapping[str, Any]], destination: str | Path) -> Path"
    ],
    "outputs": [
      {
        "artifact": "CSV exporter API",
        "location": "src/export/csv_exporter.py"
      },
      {
        "artifact": "CSV exporter unit tests",
        "location": "tests/test_csv_exporter.py"
      }
    ],
    "inputs": [
      {
        "from_task": "task-001",
        "artifact": "CSV export dependency decision",
        "location": "docs/decisions/0001-csv-export-dependency.md"
      },
      {
        "from_task": "task-001",
        "artifact": "Declared CSV export dependency",
        "location": "pyproject.toml"
      }
    ]
  },
  {
    "id": "task-003",
    "title": "Wire CSV export into the task CLI",
    "summary": "Add an export command that invokes the exporter and reports errors with a non-zero exit status.",
    "order": 3,
    "depends_on": ["task-002"],
    "ownership": "worker",
    "start_boundary": "After task-002 exposes export_tasks_to_csv in src/export/csv_exporter.py.",
    "stop_boundary": "The CLI export command calls the exporter and tests/test_cli_export.py passes.",
    "scope": [
      "Parse the export command arguments",
      "Call the exporter with tasks from the active project",
      "Return a clear error and non-zero exit status on failure"
    ],
    "out_of_scope": [
      "Changing CSV serialization rules",
      "Adding task filters"
    ],
    "api_intent": [
      "CLI command: task export --output <path>"
    ],
    "outputs": [
      {
        "artifact": "CLI export command",
        "location": "src/cli/cli.py"
      },
      {
        "artifact": "CLI export integration tests",
        "location": "tests/test_cli_export.py"
      }
    ],
    "inputs": [
      {
        "from_task": "task-002",
        "artifact": "CSV exporter API",
        "location": "src/export/csv_exporter.py"
      }
    ]
  }
]
```

### tools and commands

  - do not seek additional context via tools or filesystem access.
  - at this stage of the pipeline use your reasoning alone to determine effectual task boundaries.
  - later grooming of the task will not have access to the full task queue so its imperitive that if information be shared it should be explicitly committed to each relevant task.  