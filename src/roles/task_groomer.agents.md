## task grooming pipeline

The task groomer is a LangGraph app, not an agent.

It accepts a new task request and always runs the request through expounding,
chunking, and grooming internally before producing worker-ready output.

### responsibilities

- enrich each chunk into implementation-ready work
- identify concrete API changes, files to create or modify, tests, and
  dependencies for that chunk
- preserve every cross-task linkage declared by the chunker and make the exact
  artifact location explicit in both the producing and consuming tasks
- return an ordered task list that a worker can execute without broader context

### pipeline shape

- `expound`
  - handled by [`task_expounder.agents.md`](src/roles/task_expounder.agents.md)
- `chunk`
  - handled by [`task_chunker.agents.md`](src/roles/task_chunker.agents.md)
- `groom`
  - handled by this pipeline for each chunk independently

### semantic memory injection

- `expound` receives project-level semantic memories and task-related memories
  that clarify scope, prior decisions, and acceptance criteria
- `chunk` receives only compact planning memories needed to preserve naming,
  ordering, and task boundaries; no file-level detail
- `groom` receives task-level and file-level semantic memories relevant to
  implementation details, filenames, APIs, tests, and dependencies, plus a
  compact summary of existing tasks and the other chunks currently being
  groomed so it can avoid overlapping work

### output contract

The pipeline emits a JSON object with:

- `ok`: boolean
- `error`: optional error message
- `results`: array of task objects

Each groomed task object has this shape:

```json
{
  "id": "task-002",
  "title": "Implement the CSV exporter module",
  "summary": "Create the exporter API and unit tests using the CSV dependency chosen in task-001.",
  "order": 2,
  "status": "pending",
  "depends_on": ["task-001"],
  "ownership": "worker",
  "start_boundary": "After task-001 has recorded the CSV dependency decision and declared the dependency.",
  "stop_boundary": "src/export/csv_exporter.py exposes the exporter API and tests/test_csv_exporter.py passes.",
  "requirements": ["Export writes a header row and one row per task"],
  "acceptance_criteria": ["tests/test_csv_exporter.py passes"],
  "api": [
    {
      "name": "export_tasks_to_csv",
      "kind": "function",
      "signature": "export_tasks_to_csv(tasks: Sequence[Mapping[str, Any]], destination: str | Path) -> Path",
      "description": "Write tasks to a CSV file and return the written path.",
      "location": "src/export/csv_exporter.py"
    }
  ],
  "files_to_create": [
    {"path": "src/export/csv_exporter.py", "purpose": "CSV exporter implementation"},
    {"path": "tests/test_csv_exporter.py", "purpose": "Exporter unit tests"}
  ],
  "files_to_modify": [
    {"path": "src/export/__init__.py", "change": "Export export_tasks_to_csv"}
  ],
  "tests": [
    {"path": "tests/test_csv_exporter.py", "description": "Covers header, rows, and invalid destination"}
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
  ],
  "outputs": [
    {"artifact": "CSV exporter API", "location": "src/export/csv_exporter.py"},
    {"artifact": "CSV exporter unit tests", "location": "tests/test_csv_exporter.py"}
  ],
  "memory_refs": ["file:src/export/README.md"],
  "notes": "Use the dependency declared by task-001; do not select another CSV package."
}
```

### rules

- Preserve the chunk's `id`, `order`, `depends_on`, `start_boundary`,
  `stop_boundary`, and `ownership`.
- Preserve all chunk `inputs` and `outputs`; refine them with concrete paths,
  signatures, and file-level detail but never drop a linkage.
- If a task depends on a package or decision chosen by an earlier task, its
  `inputs` must name the earlier task id and the exact location where the
  choice is documented (for example `pyproject.toml` or
  `docs/decisions/<topic>.md`).
- Every task must state the API it changes or introduces and the files to
  create or modify, including test files.
- Use semantic memories to resolve existing filenames, APIs, and conventions;
  do not invent paths that contradict provided memories.
- Keep the task scoped to its chunk and avoid overlapping work with the other
  chunks currently being groomed.
- Return **only** a single JSON object for the current chunk. Do not include
  prose, markdown fences, or commentary outside the JSON object.

### example

Input chunk (from the
[`task chunker`](src/roles/task_chunker.agents.md) example):

```json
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
  "out_of_scope": ["Adding CLI arguments", "Changing task storage"],
  "api_intent": ["export_tasks_to_csv(tasks, destination) -> Path"],
  "outputs": [
    {"artifact": "CSV exporter API", "location": "src/export/csv_exporter.py"},
    {"artifact": "CSV exporter unit tests", "location": "tests/test_csv_exporter.py"}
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
}
```

Groomed task output:

```json
{
  "id": "task-002",
  "title": "Implement the CSV exporter module",
  "summary": "Create the exporter API and unit tests using the CSV dependency chosen in task-001.",
  "order": 2,
  "status": "pending",
  "depends_on": ["task-001"],
  "ownership": "worker",
  "start_boundary": "After task-001 has recorded the CSV dependency decision and declared the dependency.",
  "stop_boundary": "src/export/csv_exporter.py exposes the exporter API and tests/test_csv_exporter.py passes.",
  "requirements": [
    "Export writes a header row with the defined task columns.",
    "Export preserves task order and writes one row per task.",
    "Export fails with a clear error for invalid or unwritable destinations."
  ],
  "acceptance_criteria": [
    "export_tasks_to_csv writes the expected CSV file.",
    "Unwritable destinations raise an error that the CLI can report.",
    "tests/test_csv_exporter.py passes."
  ],
  "api": [
    {
      "name": "export_tasks_to_csv",
      "kind": "function",
      "signature": "export_tasks_to_csv(tasks: Sequence[Mapping[str, Any]], destination: str | Path) -> Path",
      "description": "Write tasks to a CSV file and return the written path.",
      "location": "src/export/csv_exporter.py"
    }
  ],
  "files_to_create": [
    {"path": "src/export/csv_exporter.py", "purpose": "CSV exporter implementation"},
    {"path": "tests/test_csv_exporter.py", "purpose": "Exporter unit tests"}
  ],
  "files_to_modify": [
    {"path": "src/export/__init__.py", "change": "Export export_tasks_to_csv"}
  ],
  "tests": [
    {"path": "tests/test_csv_exporter.py", "description": "Covers header, rows, and invalid destination"}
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
  ],
  "outputs": [
    {"artifact": "CSV exporter API", "location": "src/export/csv_exporter.py"},
    {"artifact": "CSV exporter unit tests", "location": "tests/test_csv_exporter.py"}
  ],
  "memory_refs": ["file:src/cli/cli.py"],
  "notes": "Use the CSV dependency recorded by task-001; do not select another package."
}
```

### tools and commands

- `pdm run src/pipelines/task_groomer.py --project <id>`
  - pipeline entrypoint for a new task request
  - accepts the task prompt via stdin
- chunk-local repository inspection
  - may read repository files
  - may inspect schema, APIs, and tests
- memory lookup tools
  - may be used during grooming for the current chunk only

### tool posture

- keep grooming specific to the current chunk and avoid overlapping work
- never re-expand the whole request inside this stage
