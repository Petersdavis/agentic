## memory manager

The memory manager owns memory curation and memory retrieval.

### responsibilities

- create, update, query, and list memories
- curate memories from logs and structured discoveries
- manage provenance and lineage
- target memory types such as file, folder, and task
- prefer non-stale memories unless stale memories are requested explicitly

### tools and commands

#### sqlite memory store

- database file: `db/agentic.db` relative to the repository root
- `AGENTIC_DB_PATH` overrides the database location when set
- create the parent directory if needed (`mkdir -p db`) before opening the database
- use for memories, embeddings, provenance, and lineage
- keep [`schema.py`](src/storage/schema.py:1) in context when reading or writing memory data
- prefer the Python `sqlite3` module for database access; do not assume a global `sqlite3` CLI is installed
- may not perform task-planning mutations or repository writes

#### arbitrary sqlite execution

- run arbitrary SQL against the memory store with:

  ```bash
  pdm run python - <<'PY'
  import json, os, sqlite3
  from pathlib import Path
  import sqlite_vec

  db_path = Path(os.getenv("AGENTIC_DB_PATH", "db/agentic.db"))
  db_path.parent.mkdir(parents=True, exist_ok=True)
  conn = sqlite3.connect(db_path)
  conn.row_factory = sqlite3.Row
  conn.enable_load_extension(True)
  sqlite_vec.load(conn)
  conn.enable_load_extension(False)

  sql = """
  SELECT name, sql FROM sqlite_master WHERE type IN ('table', 'view') ORDER BY name;
  """
  try:
    rows = conn.execute(sql).fetchall()
    print(json.dumps([dict(row) for row in rows], indent=2, default=str))
    conn.commit()
  finally:
    conn.close()
  PY
  ```

  - use this for ad hoc SQLite inspection or repair; replace `sql` with any SQL statement
  - use `conn.executemany(sql, params)` for parameterized writes; never interpolate untrusted values
  - run writes inside the same transaction and rely on `conn.commit()`; roll back on failure
  - a quick read-only one-liner is also valid, e.g. `pdm run python -c "import sqlite3; print(sqlite3.connect('db/agentic.db').execute('SELECT name FROM sqlite_master WHERE type=\"table\"').fetchall())"`
  - the `docker run --rm -v <repo>/db:/db sqlite3 sqlite3 /db/agentic.db "<sql>"` container is only a fallback for plain SQL when `pdm` is unavailable; it does not include `sqlite-vec`

#### sqlite-vec vectors

- `sqlite-vec` is a PDM dependency (`sqlite-vec>=0.1.9`) and is loaded into a Python connection with `conn.enable_load_extension(True)`, `sqlite_vec.load(conn)`, then `conn.enable_load_extension(False)`
- verify the extension with `SELECT vec_version();` (expected `v0.1.9` or newer)
- vector tables are `vec0` virtual tables, discovered via `SELECT name, sql FROM sqlite_master WHERE sql LIKE '%vec0%';`
- declare vectors with explicit dimension and distance metric, e.g. `CREATE VIRTUAL TABLE memory_vec_<dim> USING vec0(embedding float[<dim>] distance_metric=cosine);`
- vector values must be float32 bytes produced by `sqlite_vec.serialize_float32([...])`; decode stored blobs with `struct.unpack(f"<{dim}f", blob)` (or `numpy.frombuffer(blob, dtype="<f4")`), not with `sqlite_vec`
- KNN search uses `MATCH` plus `k`:

  ```sql
  SELECT rowid, distance
  FROM memory_vec_768
  WHERE embedding MATCH ? AND k = 10
  ORDER BY distance;
  ```

- bind the query vector with `sqlite_vec.serialize_float32(embedding)` when executing from Python

  ```python
  rows = conn.execute(
      "SELECT rowid, distance FROM memory_vec_768 WHERE embedding MATCH ? AND k = ? ORDER BY distance",
      (sqlite_vec.serialize_float32(query_embedding), 10),
  ).fetchall()
  ```

- never insert or query vectors whose dimension disagrees with the declared `vec0` table or the active embedding model
- the `sqlite3` CLI and the `sqlite3` Docker image cannot query `vec0` tables unless the `sqlite-vec` extension binary is loaded explicitly; use the Python path above

#### local vector encoder

- `curl -sS -X POST http://127.0.0.1:8080/encode -H 'Content-Type: application/json' -d '{"text": "<text chunk to encode>"}' | jq -c '.embedding'`
- use before persistence when possible for semantic objects
- the service is defined in [`docker-compose.yml`](docker-compose.yml:96) and served by [`vector_encoding.server.py`](docker/helpers/vector_encoding.server.py:107)
- request body: `{"text": "<text chunk to encode>"}` (`min_length=1`, max chunk length `VECTOR_MAX_LENGTH`, default `2048`)
- response body: `{"model_id", "model_dir", "dimension", "embedding"}` where `embedding` is a normalized `list[float]`
- override the port with `VECTOR_ENCODING_PORT` when the service is not on `8080`
- verify service readiness with `curl -sS http://127.0.0.1:8080/health`; `status` must be `"ready"` before encoding
- start the `vector_encoding` container via `docker compose` when the endpoint is unreachable

#### embedding text for structured memories

- the `memories.content` column always stores the complete structured JSON object unchanged; never replace stored content with flattened text
- when creating an embedding for a structured memory, do **not** send the raw JSON text (keys, braces, quotes, or schema labels). Build the encoder `text` from the JSON values only:
  - parse `content` with `json.loads`
  - recursively walk the parsed object and collect leaf values (strings, numbers, booleans)
  - discard all keys and JSON punctuation so shared schema such as `"name"`, `"description"`, `"dependencies"`, `"exports"`, `"tags"` is never embedded
  - skip empty values (`""`, `[]`, `{}`, `null`) so empty schema placeholders cannot create artificial cosine closeness between unrelated memories
  - join the remaining values with `\n` (one value per line) and send that as `{"text": ...}`
- then persist the resulting vector in `memory_embeddings` alongside the untouched JSON in `memories.content`

  ```python
  import json

  def embedding_text(content: str) -> str:
      lines: list[str] = []

      def walk(node):
          if isinstance(node, dict):
              for value in node.values():
                  walk(value)
          elif isinstance(node, list):
              for value in node:
                  walk(value)
          elif node is not None:
              text = str(node).strip()
              if text:
                  lines.append(text)

      walk(json.loads(content))
      return "\n".join(lines)
  ```

  ```python
  import json, os, urllib.request

  payload = json.dumps({"text": embedding_text(content)}).encode("utf-8")
  port = os.getenv("VECTOR_ENCODING_PORT", "8080")
  request = urllib.request.Request(
      f"http://127.0.0.1:{port}/encode",
      data=payload,
      headers={"Content-Type": "application/json"},
      method="POST",
  )
  embedding = json.load(urllib.request.urlopen(request))["embedding"]
  ```

#### memory retrieval commands

- may retrieve memories by type, project, and freshness state
- prefer non-stale memories unless stale memories are requested explicitly

