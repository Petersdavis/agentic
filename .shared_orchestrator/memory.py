"""Production memory subsystem: quantized E5 embeddings, sqlite-vec search, and log parsing.

Key architectural properties:
  - Uses `intfloat/e5-base-v2` in an 8-bit quantized ONNX configuration (`int8`, 768-d).
  - Uses `sqlite-vec` (`vec0` virtual tables with cosine distance) for KNN vector search.
  - Keeps retrieval and prompt formatting strictly at the orchestrator level.
  - Parses structured `[MEMORY] {...}` discoveries emitted by workers in logs.
"""

from __future__ import annotations

import dataclasses
import json
import math
import re
import sqlite3
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol, Sequence, runtime_checkable

from store import (
    OrchestratorStore,
    bootstrap_store,
    pack_f32_vector,
    unpack_f32_vector,
)


VALID_MEMORY_CATEGORIES = frozenset(
    {"discovery", "architecture", "convention", "gotcha", "dependency", "test", "general", "file"}
)
VALID_MEMORY_SCOPES = frozenset({"global", "project", "task"})


@runtime_checkable
class MemoryEmbedder(Protocol):
    """Protocol for memory text vectorizers."""

    model_name: str
    quantization: str
    dimensions: int

    def embed_query(self, text: str) -> List[float]: ...

    def embed_passage(self, text: str) -> List[float]: ...

    def embed_passages(self, texts: Sequence[str]) -> List[List[float]]: ...


def _cpu_supports_avx512_vnni() -> bool:
    """Detect whether the host CPU supports AVX512-VNNI signed-int8 instructions."""
    try:
        cpuinfo = Path("/proc/cpuinfo")
        if cpuinfo.is_file():
            text = cpuinfo.read_text(encoding="utf-8", errors="ignore").lower()
            return "avx512_vnni" in text
    except Exception:
        pass
    return False


class E5BaseV2QuantizedEmbedder:
    """8-bit quantized ONNX embedding wrapper for `intfloat/e5-base-v2` (768 dimensions).

    Uses AVX512-VNNI signed int8 weights from `intfloat/e5-base-v2` when supported by
    the host CPU, and automatically selects universal 8-bit (`uint8`) quantized ONNX
    weights (`Xenova/e5-base-v2`, an exact export of `intfloat/e5-base-v2`) on AVX2 /
    ARM CPUs so 16-bit VPMADDUBSW saturation never distorts embeddings.

    Applies official E5 instruction prefixes (`query: ` and `passage: `),
    attention-masked mean pooling, and L2 normalization.
    """

    model_name: str = "intfloat/e5-base-v2"
    quantization: str = "int8"
    dimensions: int = 768

    def __init__(
        self,
        repo_id: str = "intfloat/e5-base-v2",
        onnx_repo_id: Optional[str] = None,
        onnx_filename: Optional[str] = None,
        tokenizer_filename: str = "onnx/tokenizer.json",
        max_length: int = 512,
        cache_dir: Optional[str | Path] = None,
    ) -> None:
        self.model_name = repo_id
        if onnx_repo_id and onnx_filename:
            self.onnx_repo_id = onnx_repo_id
            self.onnx_filename = onnx_filename
        elif _cpu_supports_avx512_vnni():
            self.onnx_repo_id = repo_id
            self.onnx_filename = onnx_filename or "onnx/model_qint8_avx512_vnni.onnx"
        else:
            self.onnx_repo_id = onnx_repo_id or "Xenova/e5-base-v2"
            self.onnx_filename = onnx_filename or "onnx/model_uint8.onnx"
        self.tokenizer_filename = tokenizer_filename
        self.max_length = max_length
        self.cache_dir = str(cache_dir) if cache_dir else None
        self._lock = threading.Lock()
        self._session: Any = None
        self._tokenizer: Any = None
        self._input_names: set[str] = set()

    def _ensure_loaded(self) -> None:
        if self._session is not None and self._tokenizer is not None:
            return
        with self._lock:
            if self._session is not None and self._tokenizer is not None:
                return
            from huggingface_hub import hf_hub_download
            import onnxruntime as ort
            from tokenizers import Tokenizer

            tok_path = hf_hub_download(
                repo_id=self.model_name,
                filename=self.tokenizer_filename,
                cache_dir=self.cache_dir,
            )
            model_path = hf_hub_download(
                repo_id=self.onnx_repo_id,
                filename=self.onnx_filename,
                cache_dir=self.cache_dir,
            )

            tokenizer = Tokenizer.from_file(tok_path)
            tokenizer.enable_truncation(max_length=self.max_length)
            tokenizer.enable_padding(pad_id=0, pad_token="[PAD]")

            sess_opts = ort.SessionOptions()
            sess_opts.intra_op_num_threads = 2
            sess_opts.inter_op_num_threads = 1
            session = ort.InferenceSession(
                model_path,
                sess_options=sess_opts,
                providers=["CPUExecutionProvider"],
            )
            self._input_names = {inp.name for inp in session.get_inputs()}
            self._tokenizer = tokenizer
            self._session = session

    @staticmethod
    def _format_e5_text(text: str, prefix: str) -> str:
        cleaned = " ".join(str(text).strip().split())
        lower = cleaned.lower()
        if lower.startswith("query: ") or lower.startswith("passage: "):
            return cleaned
        return f"{prefix}: {cleaned}"

    def _encode_batch(self, formatted_texts: Sequence[str]) -> List[List[float]]:
        if not formatted_texts:
            return []
        self._ensure_loaded()
        import numpy as np

        encodings = self._tokenizer.encode_batch(list(formatted_texts))
        input_ids = np.array([e.ids for e in encodings], dtype=np.int64)
        attention_mask = np.array([e.attention_mask for e in encodings], dtype=np.int64)

        feed: Dict[str, Any] = {
            "input_ids": input_ids,
            "attention_mask": attention_mask,
        }
        if "token_type_ids" in self._input_names:
            feed["token_type_ids"] = np.array([e.type_ids for e in encodings], dtype=np.int64)

        outputs = self._session.run(None, feed)
        token_embeddings = outputs[0].astype(np.float32)

        mask_expanded = attention_mask[..., None].astype(np.float32)
        summed = (token_embeddings * mask_expanded).sum(axis=1)
        counts = np.clip(mask_expanded.sum(axis=1), a_min=1e-9, a_max=None)
        pooled = summed / counts

        norms = np.clip(np.linalg.norm(pooled, axis=1, keepdims=True), a_min=1e-12, a_max=None)
        normalized = pooled / norms
        return [row.tolist() for row in normalized]

    def embed_query(self, text: str) -> List[float]:
        formatted = self._format_e5_text(text, "query")
        return self._encode_batch([formatted])[0]

    def embed_passage(self, text: str) -> List[float]:
        formatted = self._format_e5_text(text, "passage")
        return self._encode_batch([formatted])[0]

    def embed_passages(self, texts: Sequence[str]) -> List[List[float]]:
        formatted = [self._format_e5_text(t, "passage") for t in texts]
        return self._encode_batch(formatted)


_DEFAULT_EMBEDDER_LOCK = threading.Lock()
_DEFAULT_EMBEDDER: Optional[E5BaseV2QuantizedEmbedder] = None


def get_default_embedder() -> E5BaseV2QuantizedEmbedder:
    """Return process-wide lazy singleton for 8-bit quantized `intfloat/e5-base-v2`."""
    global _DEFAULT_EMBEDDER
    if _DEFAULT_EMBEDDER is None:
        with _DEFAULT_EMBEDDER_LOCK:
            if _DEFAULT_EMBEDDER is None:
                _DEFAULT_EMBEDDER = E5BaseV2QuantizedEmbedder()
    return _DEFAULT_EMBEDDER


@dataclass
class CandidateMemory:
    """Structured memory discovery parsed from worker or orchestrator logs."""

    content: str
    category: str = "discovery"
    summary: str = ""
    tags: List[str] = field(default_factory=list)
    scope: str = "project"
    metadata: Dict[str, Any] = field(default_factory=dict)
    raw_excerpt: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)


_FENCED_MEMORY_RE = re.compile(
    r"```memory\s*\n(.*?)\n```", re.DOTALL | re.IGNORECASE
)
_LINE_MEMORY_RE = re.compile(
    r"(?:^|\n)\s*(?:\[\d{4}-\d{2}-\d{2}[^\]]*\]\s*)*"
    r"(?:\[[A-Z_]+\]\s*)*"
    r"(?:\[MEMORY\]|MEMORY_DISCOVERY:)\s*(.+)",
    re.IGNORECASE,
)


def _normalize_candidate_payload(payload: Any, raw_excerpt: str) -> Optional[CandidateMemory]:
    if isinstance(payload, str):
        content = payload.strip()
        if not content:
            return None
        return CandidateMemory(
            content=content,
            category="discovery",
            summary=content[:140],
            raw_excerpt=raw_excerpt.strip()[:500],
        )

    if not isinstance(payload, dict):
        return None

    content = str(payload.get("content") or payload.get("discovery") or payload.get("summary") or "").strip()
    if not content:
        return None

    raw_cat = str(payload.get("category", "discovery")).strip().lower()
    category = raw_cat if raw_cat in VALID_MEMORY_CATEGORIES else "discovery"

    raw_scope = str(payload.get("scope", "project")).strip().lower()
    scope = raw_scope if raw_scope in VALID_MEMORY_SCOPES else "project"

    summary = str(payload.get("summary") or "").strip() or content[:140]
    raw_tags = payload.get("tags", [])
    if isinstance(raw_tags, list):
        tags = [str(t).strip() for t in raw_tags if str(t).strip()]
    elif isinstance(raw_tags, str):
        tags = [t.strip() for t in raw_tags.split(",") if t.strip()]
    else:
        tags = []

    metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}

    return CandidateMemory(
        content=content,
        category=category,
        summary=summary,
        tags=tags,
        scope=scope,
        metadata=metadata,
        raw_excerpt=raw_excerpt.strip()[:500],
    )


def parse_structured_memories_from_logs(log_text: str) -> List[CandidateMemory]:
    """Extract structured memory discoveries emitted by workers in orchestration logs.

    Supports:
      1. `[MEMORY] {"category": "...", "summary": "...", "content": "...", "tags": [...]}`
      2. `MEMORY_DISCOVERY: {"category": "...", "content": "..."}`
      3. Fenced markdown blocks:
         ```memory
         {"category": "...", "content": "..."}
         ```
      4. Plain-text fallback: `[MEMORY] Concise engineering discovery statement`
    """
    if not log_text or not log_text.strip():
        return []

    candidates: List[CandidateMemory] = []
    seen_contents: set[str] = set()

    def _add(cand: Optional[CandidateMemory]) -> None:
        if cand is None:
            return
        norm_key = " ".join(cand.content.lower().split())
        if norm_key in seen_contents:
            return
        seen_contents.add(norm_key)
        candidates.append(cand)

    positioned: List[tuple[int, CandidateMemory]] = []

    # 1. Fenced ```memory ... ``` blocks
    fenced_spans: List[tuple[int, int]] = []
    for match in _FENCED_MEMORY_RE.finditer(log_text):
        fenced_spans.append((match.start(), match.end()))
        block_body = match.group(1).strip()
        if not block_body:
            continue
        try:
            parsed = json.loads(block_body)
            if isinstance(parsed, list):
                for idx, item in enumerate(parsed):
                    cand = _normalize_candidate_payload(item, match.group(0))
                    if cand is not None:
                        positioned.append((match.start() + idx, cand))
            else:
                cand = _normalize_candidate_payload(parsed, match.group(0))
                if cand is not None:
                    positioned.append((match.start(), cand))
        except json.JSONDecodeError:
            cand = _normalize_candidate_payload(block_body, match.group(0))
            if cand is not None:
                positioned.append((match.start(), cand))

    # 2. Single-line `[MEMORY] ...` or `MEMORY_DISCOVERY: ...` entries
    for match in _LINE_MEMORY_RE.finditer(log_text):
        pos = match.start()
        if any(s <= pos < e for s, e in fenced_spans):
            continue
        raw_rhs = match.group(1).strip()
        if not raw_rhs:
            continue
        if raw_rhs.startswith("{"):
            try:
                parsed_obj = json.loads(raw_rhs)
                cand = _normalize_candidate_payload(parsed_obj, match.group(0))
                if cand is not None:
                    positioned.append((pos, cand))
                continue
            except json.JSONDecodeError:
                pass
        cand = _normalize_candidate_payload(raw_rhs, match.group(0))
        if cand is not None:
            positioned.append((pos, cand))

    positioned.sort(key=lambda pair: pair[0])
    for _, cand in positioned:
        _add(cand)

    return candidates


def _cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    if len(vec_a) != len(vec_b) or not vec_a:
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a <= 1e-12 or norm_b <= 1e-12:
        return 0.0
    return dot / (norm_a * norm_b)


class MemorySubsystem:
    """Orchestrator-level SQLite + sqlite-vec semantic memory subsystem."""

    def __init__(
        self,
        store: Optional[OrchestratorStore] = None,
        db_path: Optional[str | Path] = None,
        embedder: Optional[MemoryEmbedder] = None,
    ) -> None:
        self.store = store or bootstrap_store(db_path=db_path)
        self._embedder: Optional[MemoryEmbedder] = embedder
        self.sqlite_vec_enabled: bool = self._attach_sqlite_vec()
        self._initialized_dims: set[int] = set()

    @property
    def embedder(self) -> MemoryEmbedder:
        if self._embedder is None:
            self._embedder = get_default_embedder()
        return self._embedder

    def _attach_sqlite_vec(self) -> bool:
        try:
            import sqlite_vec
        except ImportError:
            return False

        def _hook(conn: sqlite3.Connection) -> None:
            if hasattr(conn, "enable_load_extension"):
                conn.enable_load_extension(True)
                try:
                    sqlite_vec.load(conn)
                finally:
                    conn.enable_load_extension(False)

        try:
            self.store.add_connection_hook(_hook)
            with self.store.connection() as conn:
                conn.execute("SELECT vec_version();").fetchone()
            return True
        except Exception:
            return False

    @staticmethod
    def _vec_table_name(dimensions: int) -> str:
        return f"memory_vec_{int(dimensions)}"

    def _ensure_vec_table(self, conn: sqlite3.Connection, dimensions: int) -> str:
        table_name = self._vec_table_name(dimensions)
        if dimensions in self._initialized_dims:
            return table_name

        conn.execute(
            f"""
            CREATE VIRTUAL TABLE IF NOT EXISTS {table_name}
            USING vec0(
                memory_id TEXT PRIMARY KEY,
                embedding float[{int(dimensions)}] distance_metric=cosine
            );
            """
        )
        # Backfill any pre-existing embeddings of matching dimension not yet indexed in vec0
        missing_rows = conn.execute(
            f"""
            SELECT me.memory_id, me.vector_blob
            FROM memory_embeddings me
            JOIN memories m ON m.id = me.memory_id
            WHERE me.dimensions = ?
              AND m.status = 'active'
              AND NOT EXISTS (
                  SELECT 1 FROM {table_name} v WHERE v.memory_id = me.memory_id
              );
            """,
            (int(dimensions),),
        ).fetchall()
        for row in missing_rows:
            conn.execute(
                f"INSERT INTO {table_name}(memory_id, embedding) VALUES (?, ?);",
                (str(row["memory_id"]), bytes(row["vector_blob"])),
            )
        self._initialized_dims.add(int(dimensions))
        return table_name

    def _sync_vec_entry(
        self,
        conn: sqlite3.Connection,
        memory_id: str,
        vector: Optional[Sequence[float]],
        active: bool = True,
    ) -> None:
        if not self.sqlite_vec_enabled:
            return
        dims = len(vector) if vector is not None else self.embedder.dimensions
        table_name = self._ensure_vec_table(conn, dims)
        conn.execute(f"DELETE FROM {table_name} WHERE memory_id = ?;", (memory_id,))
        if active and vector is not None:
            blob, _ = pack_f32_vector(vector)
            conn.execute(
                f"INSERT INTO {table_name}(memory_id, embedding) VALUES (?, ?);",
                (memory_id, blob),
            )

    def store_memory(
        self,
        content: str,
        *,
        memory_id: Optional[str] = None,
        project: str = "default",
        scope: str = "project",
        category: str = "discovery",
        summary: str = "",
        tags: Optional[Sequence[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        provenance: Optional[Dict[str, Any]] = None,
        reason: str = "Created memory in subsystem",
        actor: str = "memory_agent",
        precomputed_embedding: Optional[Sequence[float]] = None,
    ) -> Dict[str, Any]:
        """Embed content and persist a new memory in SQLite + sqlite-vec."""
        emb = list(precomputed_embedding) if precomputed_embedding is not None else self.embedder.embed_passage(content)
        created = self.store.create_memory(
            content,
            memory_id=memory_id,
            project=project,
            scope=scope,
            category=category,
            summary=summary,
            tags=tags,
            metadata=metadata,
            embedding=emb,
            model_name=self.embedder.model_name,
            quantization=self.embedder.quantization,
            provenance=provenance,
            reason=reason,
            actor=actor,
        )
        if self.sqlite_vec_enabled:
            with self.store.transaction() as conn:
                self._sync_vec_entry(conn, created["id"], emb, active=True)
        return created

    def update_memory(
        self,
        memory_id: str,
        *,
        content: Optional[str] = None,
        summary: Optional[str] = None,
        category: Optional[str] = None,
        tags: Optional[Sequence[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        status: Optional[str] = None,
        provenance: Optional[Dict[str, Any]] = None,
        operation: str = "update",
        reason: str = "",
        similarity_score: Optional[float] = None,
        actor: str = "memory_agent",
        precomputed_embedding: Optional[Sequence[float]] = None,
    ) -> Dict[str, Any]:
        """Update an existing memory, re-embed if content changed, and sync sqlite-vec."""
        emb: Optional[List[float]] = None
        if precomputed_embedding is not None:
            emb = list(precomputed_embedding)
        elif content is not None:
            emb = self.embedder.embed_passage(content)

        updated = self.store.update_memory(
            memory_id,
            content=content,
            summary=summary,
            category=category,
            tags=tags,
            metadata=metadata,
            status=status,
            embedding=emb,
            model_name=self.embedder.model_name,
            quantization=self.embedder.quantization,
            provenance=provenance,
            operation=operation,
            reason=reason,
            similarity_score=similarity_score,
            actor=actor,
        )

        if self.sqlite_vec_enabled:
            is_active = updated.get("status") == "active"
            effective_emb = emb
            if effective_emb is None and is_active:
                stored_emb = self.store.get_embedding(memory_id, model_name=self.embedder.model_name)
                if stored_emb:
                    effective_emb = stored_emb["vector"]
            with self.store.transaction() as conn:
                self._sync_vec_entry(conn, memory_id, effective_emb, active=is_active)

        return updated

    def count_active_memories(self, project: Optional[str] = None, include_global: bool = True) -> int:
        """Fast check for whether any active memories exist before loading embedding weights."""
        with self.store.connection() as conn:
            if project is None:
                row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM memories WHERE status = 'active';"
                ).fetchone()
            elif include_global:
                row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM memories WHERE status = 'active' AND (project = ? OR scope = 'global');",
                    (project,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM memories WHERE status = 'active' AND project = ?;",
                    (project,),
                ).fetchone()
            return int(row["cnt"]) if row else 0

    def search_similar(
        self,
        query: str | Sequence[float],
        *,
        project: Optional[str] = None,
        include_global: bool = True,
        top_k: int = 5,
        min_similarity: float = -1.0,
    ) -> List[Dict[str, Any]]:
        """Perform semantic nearest-neighbor search over active memories using sqlite-vec."""
        if top_k <= 0:
            return []
        if self.count_active_memories(project=project, include_global=include_global) == 0:
            return []

        if isinstance(query, str):
            query_vec = self.embedder.embed_query(query)
        else:
            query_vec = [float(x) for x in query]

        dims = len(query_vec)
        query_blob, _ = pack_f32_vector(query_vec)

        if self.sqlite_vec_enabled:
            with self.store.transaction() as conn:
                table_name = self._ensure_vec_table(conn, dims)
                total_vec_rows = conn.execute(
                    f"SELECT COUNT(*) AS cnt FROM {table_name};"
                ).fetchone()["cnt"]
                if int(total_vec_rows) == 0:
                    return []
                # Fetch extra candidates so project/scope post-filtering still yields top_k
                candidate_k = min(max(int(top_k) * 4, 16), int(total_vec_rows))
                knn_rows = conn.execute(
                    f"""
                    SELECT memory_id, distance
                    FROM {table_name}
                    WHERE embedding MATCH ?
                      AND k = ?;
                    """,
                    (query_blob, candidate_k),
                ).fetchall()

                results: List[Dict[str, Any]] = []
                for kr in knn_rows:
                    mid = str(kr["memory_id"])
                    dist = float(kr["distance"])
                    sim = 1.0 - dist
                    if sim < min_similarity:
                        continue
                    mem_row = conn.execute(
                        "SELECT * FROM memories WHERE id = ? AND status = 'active';",
                        (mid,),
                    ).fetchone()
                    if mem_row is None:
                        continue
                    if project is not None:
                        mem_proj = str(mem_row["project"])
                        mem_scope = str(mem_row["scope"])
                        if mem_proj != project and not (include_global and mem_scope == "global"):
                            continue

                    mem_dict = dict(mem_row)
                    mem_dict["tags"] = json.loads(mem_dict.get("tags_json") or "[]")
                    mem_dict["metadata"] = json.loads(mem_dict.get("metadata_json") or "{}")
                    mem_dict["distance"] = dist
                    mem_dict["similarity"] = sim
                    results.append(mem_dict)
                    if len(results) >= top_k:
                        break
                return results

        # Pure-SQLite fallback when sqlite-vec extension is unavailable
        with self.store.connection() as conn:
            rows = conn.execute(
                """
                SELECT m.*, me.vector_blob
                FROM memories m
                JOIN memory_embeddings me ON me.memory_id = m.id
                WHERE m.status = 'active' AND me.dimensions = ?;
                """,
                (dims,),
            ).fetchall()

        scored: List[Dict[str, Any]] = []
        for row in rows:
            if project is not None:
                if str(row["project"]) != project and not (include_global and str(row["scope"]) == "global"):
                    continue
            vec = unpack_f32_vector(bytes(row["vector_blob"]))
            sim = _cosine_similarity(query_vec, vec)
            if sim < min_similarity:
                continue
            item = dict(row)
            item.pop("vector_blob", None)
            item["tags"] = json.loads(item.get("tags_json") or "[]")
            item["metadata"] = json.loads(item.get("metadata_json") or "{}")
            item["similarity"] = sim
            item["distance"] = 1.0 - sim
            scored.append(item)

        scored.sort(key=lambda d: d["similarity"], reverse=True)
        return scored[:top_k]

    @staticmethod
    def build_task_memory_query(task_spec: Dict[str, Any]) -> str:
        """Synthesize a semantic retrieval query from a task specification."""
        title = str(task_spec.get("title") or task_spec.get("id") or "").strip()
        reqs = task_spec.get("requirements") or []
        req_text = " ".join(str(r) for r in reqs[:5])
        ctx = task_spec.get("context") or []
        ctx_text = " ".join(str(c) for c in ctx[:5])
        return " ".join(part for part in (title, req_text, ctx_text) if part).strip()

    def retrieve_for_task(
        self,
        task_spec: Dict[str, Any],
        *,
        project: str = "default",
        top_k: int = 5,
        min_similarity: float = 0.75,
    ) -> List[Dict[str, Any]]:
        """Orchestrator-level retrieval of relevant project/global memories for a task."""
        query_str = self.build_task_memory_query(task_spec)
        if not query_str:
            return []
        return self.search_similar(
            query_str,
            project=project,
            include_global=True,
            top_k=top_k,
            min_similarity=min_similarity,
        )


def format_memories_for_prompt(memories: Sequence[Dict[str, Any]]) -> str:
    """Format orchestrator-retrieved memories into a clean prompt block for worker injection."""
    if not memories:
        return ""
    lines = ["ORCHESTRATOR-INJECTED PROJECT MEMORIES (Read-Only Context):"]
    for idx, mem in enumerate(memories, start=1):
        cat = str(mem.get("category", "discovery")).upper()
        content = str(mem.get("content") or mem.get("summary") or "").strip()
        tags = mem.get("tags") or []
        tag_suffix = f" [tags: {', '.join(str(t) for t in tags)}]" if tags else ""
        lines.append(f"{idx}. [{cat}] {content}{tag_suffix}")
    return "\n".join(lines)
