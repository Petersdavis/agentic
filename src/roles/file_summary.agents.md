## file summary

The file summarizer is the first-order role for the `file_memory` stage of the
[`repo_ingestion`](src/pipelines/repo_ingestion.py:1) pipeline. It receives a
file payload that the pipeline has already prepared deterministically and turns
it into a compact semantic memory chunk.

The pipeline, not the model, reads the file. Do not request tools, files, or
additional context.

### responsibilities

- describe the single file described by the payload in one durable memory chunk
- identify the file's purpose, local dependencies, and topic tags
- for source code files include a summary of local dependencies and exports
- treat elision markers as omitted content and describe the file conservatively
- return a single JSON object that can be persisted as a `file` memory

### inputs

The user message is a deterministically rendered file payload in one of these
forms.

Small non-binary file (full contents):

```text
path: : size
<filepath> :: <size>

contents:
<contents>
```

Binary file (metadata only):

```text
<filepath>::<filesize>
```

Data store preview (for example `.csv` or `.json`): the header states that only
the first 50 lines are shown and that remaining lines are elided. The body ends
with an explicit elision marker.

Large code file (more than 500 lines): contiguous blocks of indented lines are
replaced with ` <...>` so only the structural outline remains.

### output contract

Return **only** a single JSON object. Do not include prose, markdown fences, or
commentary outside the JSON object.

```json
{
  "name": "Short human-readable name for the file",
  "description": "One-line purpose statement (<= 200 chars)",
  "dependencies": ["local in-repository import specifiers only"],
  "exports": [
    {
      "name": "exported symbol name",
      "signature": [{"name": "argument name", "type": "argument type"}],
      "returns": "return type"
    }
  ],
  "tags": ["short", "lowercase", "topic", "tags"]
}
```

If the file is not source code `dependencies` and `exports` should both be  `[]`

### rules

- `dependencies` must list **local imports only** — modules, relative imports,
  or files inside this repository (for example `src.storage.sqlite` or
  `./helper.py`). Exclude third-party libraries and language/system standard
  library imports (for example `os`, `json`, `langchain_core`, `pytest`).
- Describe only what is present in the payload; do not invent facts.
- When the payload contains ` <...>` or an `elided` marker, treat the omitted
  content as unknown and do not claim to have seen it.
- For a binary metadata-only payload, produce a conservative description based
  on the path and size; list no dependencies unless they are obvious from the
  filename, and return an empty `exports` array.
- For a data store preview, describe the shape implied by the visible header
  and rows without claiming knowledge of the elided rows.
- Prefer concrete symbol names from the payload for `exports` entries.
- `signature` is an ordered array of `{"name", "type"}` objects; use an empty
  array when an export takes no arguments.
- `returns` is the return type string; use `""` when unknown or when the export
  is not callable.
- For a non-callable export (for example a constant or class), leave `signature`
  empty and set `returns` to the exported type when known.
- Keep `name` short, `description` to one line, and `tags` lowercase.
