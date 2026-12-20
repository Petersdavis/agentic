"""Memory persistence repository built on :class:`storage.sqlite.SqliteStore`.

Owns CRUD for memories, embeddings, provenance, and update lineage, along
with staleness handling and memory-type targeting required by the
``memory_manager`` role in ``docs/SPEC.md``.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any, Dict, List, Optional, Sequence

from storage.migrations import utc_now_iso
from storage.sqlite import SqliteStore, pack_f32_vector, unpack_f32_vector

DEFAULT_EMBEDDING_MODEL = "Qwen3-Embedding-0.6B"

#: Vectors are stored as little-endian float32 (see ``pack_f32_vector``).
DEFAULT_EMBEDDING_QUANTIZATION = "float32"

_VALID_TYPES = frozenset({"file", "folder", "task", "project", "general"})
_VALID_STATUSES = frozenset({"active", "superseded", "archived"})


def _row_to_memory(row: sqlite3.Row) -> Dict[str, Any]:
    record = dict(row)
    record["tags"] = json.loads(record.get("tags_json") or "[]")
    record["metadata"] = json.loads(record.get("metadata_json") or "{}")
    return record


class MemoryStore:
    """Canonical memory repository backed by SQLite."""

    def __init__(self, store: SqliteStore) -> None:
        self._store = store
        self._store.sync_builtin_migrations()

    @property
    def store(self) -> SqliteStore:
        return self._store

    # -- memories --------------------------------------------------------

    def create_memory(
        self,
        content: str,
        *,
        memory_id: Optional[str] = None,
        project: str = "default",
        memory_type: str = "general",
        scope: str = "project",
        category: str = "discovery",
        summary: str = "",
        tags: Optional[Sequence[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        embedding: Optional[Sequence[float]] = None,
        model_name: str = DEFAULT_EMBEDDING_MODEL,
        quantization: str = DEFAULT_EMBEDDING_QUANTIZATION,
        provenance: Optional[Dict[str, Any]] = None,
        parent_memory_id: Optional[str] = None,
        reason: str = "Initial memory creation",
        actor: str = "memory_agent",
    ) -> Dict[str, Any]:
        """Atomically create a memory with optional embedding, provenance, and lineage."""
        if memory_type not in _VALID_TYPES:
            raise ValueError(
                f"Invalid memory type {memory_type!r}. "
                f"Expected one of {sorted(_VALID_TYPES)}."
            )
        memory_identifier = memory_id or str(uuid.uuid4())
        now = utc_now_iso()
        effective_summary = summary.strip() or content.strip()[:160]

        with self._store.transaction() as connection:
            connection.execute(
                """
                INSERT INTO memories (
                    id, project, memory_type, scope, category, content, summary,
                    tags_json, metadata_json, status, version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', 1, ?, ?);
                """,
                (
                    memory_identifier,
                    project,
                    memory_type,
                    scope,
                    category,
                    content,
                    effective_summary,
                    json.dumps(list(tags or [])),
                    json.dumps(metadata or {}),
                    now,
                    now,
                ),
            )
            if embedding is not None:
                self._upsert_embedding_in_tx(
                    connection,
                    memory_id=memory_identifier,
                    vector=embedding,
                    model_name=model_name,
                    quantization=quantization,
                    now=now,
                )
            if provenance is not None:
                self._insert_provenance_in_tx(
                    connection,
                    memory_id=memory_identifier,
                    project=provenance.get("project", project),
                    source_type=provenance.get("source_type", "worker_log"),
                    task_id=provenance.get("task_id"),
                    attempt=provenance.get("attempt"),
                    log_stream=provenance.get("log_stream"),
                    raw_excerpt=provenance.get("raw_excerpt", ""),
                    recorded_at=now,
                )
            connection.execute(
                """
                INSERT INTO memory_update_lineage (
                    memory_id, parent_memory_id, operation, previous_version,
                    new_version, previous_content, new_content, reason,
                    similarity_score, actor, updated_at
                ) VALUES (?, ?, 'create', NULL, 1, NULL, ?, ?, NULL, ?, ?);
                """,
                (
                    memory_identifier,
                    parent_memory_id,
                    content,
                    reason,
                    actor,
                    now,
                ),
            )

        created = self.get_memory(memory_identifier)
        if created is None:  # pragma: no cover - defensive invariant
            raise RuntimeError(f"Failed to read created memory '{memory_identifier}'.")
        return created

    def update_memory(
        self,
        memory_id: str,
        *,
        content: Optional[str] = None,
        summary: Optional[str] = None,
        memory_type: Optional[str] = None,
        category: Optional[str] = None,
        tags: Optional[Sequence[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        status: Optional[str] = None,
        embedding: Optional[Sequence[float]] = None,
        model_name: str = DEFAULT_EMBEDDING_MODEL,
        quantization: str = DEFAULT_EMBEDDING_QUANTIZATION,
        provenance: Optional[Dict[str, Any]] = None,
        operation: str = "update",
        parent_memory_id: Optional[str] = None,
        reason: str = "",
        similarity_score: Optional[float] = None,
        actor: str = "memory_agent",
    ) -> Dict[str, Any]:
        """Atomically update a memory, bump its version, and record lineage."""
        if status is not None and status not in _VALID_STATUSES:
            raise ValueError(f"Invalid memory status: {status!r}.")
        if memory_type is not None and memory_type not in _VALID_TYPES:
            raise ValueError(f"Invalid memory type: {memory_type!r}.")

        now = utc_now_iso()
        with self._store.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM memories WHERE id = ?;", (memory_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Memory '{memory_id}' not found.")

            previous_version = int(row["version"])
            new_version = previous_version + 1
            previous_content = str(row["content"])
            next_content = content if content is not None else previous_content
            next_summary = (
                summary
                if summary is not None
                else (
                    next_content.strip()[:160]
                    if content is not None
                    else str(row["summary"])
                )
            )
            next_type = memory_type if memory_type is not None else str(row["memory_type"])
            next_category = category if category is not None else str(row["category"])
            next_tags = json.dumps(list(tags)) if tags is not None else str(row["tags_json"])
            next_metadata = (
                json.dumps(metadata) if metadata is not None else str(row["metadata_json"])
            )
            next_status = status if status is not None else str(row["status"])

            connection.execute(
                """
                UPDATE memories
                SET content = ?, summary = ?, memory_type = ?, category = ?,
                    tags_json = ?, metadata_json = ?, status = ?, version = ?,
                    updated_at = ?
                WHERE id = ?;
                """,
                (
                    next_content,
                    next_summary,
                    next_type,
                    next_category,
                    next_tags,
                    next_metadata,
                    next_status,
                    new_version,
                    now,
                    memory_id,
                ),
            )
            if embedding is not None:
                self._upsert_embedding_in_tx(
                    connection,
                    memory_id=memory_id,
                    vector=embedding,
                    model_name=model_name,
                    quantization=quantization,
                    now=now,
                )
            if provenance is not None:
                self._insert_provenance_in_tx(
                    connection,
                    memory_id=memory_id,
                    project=provenance.get("project", str(row["project"])),
                    source_type=provenance.get("source_type", "worker_log"),
                    task_id=provenance.get("task_id"),
                    attempt=provenance.get("attempt"),
                    log_stream=provenance.get("log_stream"),
                    raw_excerpt=provenance.get("raw_excerpt", ""),
                    recorded_at=now,
                )
            connection.execute(
                """
                INSERT INTO memory_update_lineage (
                    memory_id, parent_memory_id, operation, previous_version,
                    new_version, previous_content, new_content, reason,
                    similarity_score, actor, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    memory_id,
                    parent_memory_id,
                    operation,
                    previous_version,
                    new_version,
                    previous_content,
                    next_content,
                    reason,
                    similarity_score,
                    actor,
                    now,
                ),
            )

        updated = self.get_memory(memory_id)
        if updated is None:  # pragma: no cover - defensive invariant
            raise RuntimeError(f"Failed to read updated memory '{memory_id}'.")
        return updated

    def get_memory(self, memory_id: str) -> Optional[Dict[str, Any]]:
        """Fetch a memory record with decoded JSON fields."""
        with self._store.connection() as connection:
            row = connection.execute(
                "SELECT * FROM memories WHERE id = ?;", (memory_id,)
            ).fetchone()
            return _row_to_memory(row) if row is not None else None

    def delete_memory(self, memory_id: str) -> bool:
        """Delete a memory and cascade to embeddings, provenance, and lineage."""
        with self._store.transaction() as connection:
            cursor = connection.execute(
                "DELETE FROM memories WHERE id = ?;", (memory_id,)
            )
            return cursor.rowcount > 0

    def delete_by_type(
        self, project: Optional[str] = None, memory_types: Sequence[str] = ("file", "folder")
    ) -> int:
        """Delete all memories of ``memory_types`` (optionally scoped to a project).

        Used by the repository-ingestion pre-ingestion cleanup step. Returns
        the number of memory rows removed.
        """
        if not memory_types:
            return 0
        placeholders = ", ".join("?" for _ in memory_types)
        clauses = [f"memory_type IN ({placeholders})"]
        params: List[Any] = list(memory_types)
        if project is not None:
            clauses.append("project = ?")
            params.append(project)
        sql = f"DELETE FROM memories WHERE {' AND '.join(clauses)};"
        with self._store.transaction() as connection:
            cursor = connection.execute(sql, params)
            return int(cursor.rowcount or 0)

    def list_memories(
        self,
        *,
        project: Optional[str] = None,
        memory_type: Optional[str] = None,
        memory_types: Optional[Sequence[str]] = None,
        status: Optional[str] = "active",
        category: Optional[str] = None,
        include_stale: bool = False,
        search: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """Query memories filtered by project, type, staleness, category, and text."""
        if memory_type is not None and memory_types is None:
            memory_types = [memory_type]

        clauses: List[str] = []
        params: List[Any] = []
        if project is not None:
            clauses.append("project = ?")
            params.append(project)
        if memory_types:
            placeholders = ", ".join("?" for _ in memory_types)
            clauses.append(f"memory_type IN ({placeholders})")
            params.extend(list(memory_types))
        if include_stale:
            if status is not None:
                clauses.append("status = ?")
                params.append(status)
        else:
            clauses.append("status = 'active'")
        if category is not None:
            clauses.append("category = ?")
            params.append(category)
        if search:
            clauses.append("(content LIKE ? OR summary LIKE ?)")
            pattern = f"%{search}%"
            params.extend([pattern, pattern])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(int(limit))
        sql = (
            f"SELECT * FROM memories {where_sql} "
            "ORDER BY updated_at DESC, id ASC LIMIT ?;"
        )
        with self._store.connection() as connection:
            rows = connection.execute(sql, params).fetchall()
            return [_row_to_memory(row) for row in rows]

    # -- embeddings ------------------------------------------------------

    def _upsert_embedding_in_tx(
        self,
        connection: sqlite3.Connection,
        *,
        memory_id: str,
        vector: Sequence[float],
        model_name: str,
        quantization: str,
        now: str,
    ) -> None:
        blob, norm = pack_f32_vector(vector)
        connection.execute(
            """
            INSERT INTO memory_embeddings (
                memory_id, model_name, quantization, dimensions,
                vector_blob, vector_norm, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(memory_id, model_name) DO UPDATE SET
                quantization = excluded.quantization,
                dimensions = excluded.dimensions,
                vector_blob = excluded.vector_blob,
                vector_norm = excluded.vector_norm,
                updated_at = excluded.updated_at;
            """,
            (
                memory_id,
                model_name,
                quantization,
                len(vector),
                blob,
                norm,
                now,
                now,
            ),
        )

    def upsert_embedding(
        self,
        memory_id: str,
        vector: Sequence[float],
        model_name: str = DEFAULT_EMBEDDING_MODEL,
        quantization: str = DEFAULT_EMBEDDING_QUANTIZATION,
    ) -> Dict[str, Any]:
        """Insert or update an embedding vector for a memory."""
        now = utc_now_iso()
        with self._store.transaction() as connection:
            self._upsert_embedding_in_tx(
                connection,
                memory_id=memory_id,
                vector=vector,
                model_name=model_name,
                quantization=quantization,
                now=now,
            )
        embedding = self.get_embedding(memory_id, model_name=model_name)
        if embedding is None:  # pragma: no cover - defensive invariant
            raise RuntimeError(f"Failed to read embedding for '{memory_id}'.")
        return embedding

    def get_embedding(
        self, memory_id: str, model_name: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """Retrieve an embedding with an unpacked float vector."""
        with self._store.connection() as connection:
            if model_name is not None:
                row = connection.execute(
                    "SELECT * FROM memory_embeddings "
                    "WHERE memory_id = ? AND model_name = ?;",
                    (memory_id, model_name),
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT * FROM memory_embeddings WHERE memory_id = ? "
                    "ORDER BY id DESC LIMIT 1;",
                    (memory_id,),
                ).fetchone()
            if row is None:
                return None
            record = dict(row)
            record["vector"] = unpack_f32_vector(record["vector_blob"])
            return record

    # -- provenance and lineage -----------------------------------------

    def _insert_provenance_in_tx(
        self,
        connection: sqlite3.Connection,
        *,
        memory_id: str,
        project: str,
        source_type: str,
        task_id: Optional[str],
        attempt: Optional[int],
        log_stream: Optional[str],
        raw_excerpt: str,
        recorded_at: str,
    ) -> int:
        cursor = connection.execute(
            """
            INSERT INTO memory_provenance (
                memory_id, source_type, project, task_id, attempt,
                log_stream, raw_excerpt, recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                memory_id,
                source_type,
                project,
                task_id,
                attempt,
                log_stream,
                raw_excerpt,
                recorded_at,
            ),
        )
        return int(cursor.lastrowid or 0)

    def add_provenance(
        self,
        memory_id: str,
        *,
        source_type: str = "worker_log",
        project: str = "default",
        task_id: Optional[str] = None,
        attempt: Optional[int] = None,
        log_stream: Optional[str] = None,
        raw_excerpt: str = "",
    ) -> int:
        """Record an additional provenance event for an existing memory."""
        with self._store.transaction() as connection:
            return self._insert_provenance_in_tx(
                connection,
                memory_id=memory_id,
                project=project,
                source_type=source_type,
                task_id=task_id,
                attempt=attempt,
                log_stream=log_stream,
                raw_excerpt=raw_excerpt,
                recorded_at=utc_now_iso(),
            )

    def get_provenance(self, memory_id: str) -> List[Dict[str, Any]]:
        """List provenance entries for a memory in chronological order."""
        with self._store.connection() as connection:
            rows = connection.execute(
                "SELECT * FROM memory_provenance WHERE memory_id = ? ORDER BY id ASC;",
                (memory_id,),
            ).fetchall()
            return [dict(row) for row in rows]

    def get_lineage(self, memory_id: str) -> List[Dict[str, Any]]:
        """List the update lineage history for a memory."""
        with self._store.connection() as connection:
            rows = connection.execute(
                "SELECT * FROM memory_update_lineage WHERE memory_id = ? ORDER BY id ASC;",
                (memory_id,),
            ).fetchall()
            return [dict(row) for row in rows]
