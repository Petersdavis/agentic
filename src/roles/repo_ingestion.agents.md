## repository ingestion pipeline

The repository ingestion pipeline turns a repository tree into file and folder memories.

It has a unique call path in [`src/pipelines/repo_ingestion.py`](src/pipelines/repo_ingestion.py:1).

### responsibilities

- recursively scan the repository for non-gitignored files and folders
- summarize eligible files into compact semantic chunks
- summarize folders after child memories exist
- avoid sending large blobs, binary objects, or oversized JSON to the summarizer

### stages and commands

- `scan`
  - filesystem traversal only
  - no LLM calls
  - no persistence
- `file_memory`
   - `pdm run src/pipelines/repo_ingestion.py`
  - may read file contents only when thresholds allow
  - may call the summarizer LLM
  - may persist file memories through SQLite-backed memory tools
- `folder_memory`
   - `pdm run src/pipelines/repo_ingestion.py`
  - may gather child summaries
  - may call the summarizer LLM
  - may persist folder memories through SQLite-backed memory tools
- the pipeline should favor folder summaries when a directory is large

### tool posture

- use filesystem inspection tools for traversal
- use memory tools for persistence and retrieval
- use vectorization support for semantic objects before persistence when available
