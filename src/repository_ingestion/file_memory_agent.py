"""LLM-backed file and folder memory authoring.

``FileMemoryAgent`` owns the semantic summarization contract for repository
ingestion. It accepts an injected callable ``model`` (or a LangChain chat
model) and an optional :class:`storage.memory_store.MemoryStore` so the
pipeline can control both the LLM and persistence dependencies.

The ``file_summary`` role prompt from ``src/roles/file_summary.agents.md`` is
always sent first as the system message; the deterministically rendered file
payload is sent as the user message.

Design notes:

* LLM failures degrade gracefully to deterministic fallback chunks built
  from extractor hints, so ingestion never fails on a missing API key.
* File payloads are prepared deterministically by the pipeline (full contents,
  metadata-only binary, data-store preview, or indented-block elision).
* The agent never imports or executes repository code.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from langchain_core.messages import HumanMessage, SystemMessage

from pipelines.base import load_role_prompt, message_text
from repository_ingestion.extractors import FileAnalysis, analyze_file
from embedding_client import (  # noqa: E402
    EmbeddingCallable,
    default_embedder,
)
from repository_ingestion.file_memory_prompt import (
    build_file_memory_prompt,
    build_folder_memory_prompt,
    is_binary_bytes,
    render_fallback_file_content,
    render_fallback_folder_content,
)
from repository_ingestion.scanner import (
    ScanConfig,
    ScannedFile,
    detect_language,
    scan_repository,
)
from repository_ingestion.types import FileMemoryChunk, FolderMemoryChunk

#: Role file sent first as the system prompt for file summaries.
FILE_SUMMARY_ROLE_FILE = "file_summary.agents.md"


def _call_model(
    model: Any,
    system_prompt: str,
    user_prompt: str,
    *,
    telemetry: Any = None,
    project: Optional[str] = None,
    stream: str = "memory",
    stage: str = "file_memory",
) -> Optional[str]:
    """Invoke ``model`` with the role first and the user payload second."""
    if model is None:
        return None
    messages = [
        SystemMessage(content=system_prompt),
        HumanMessage(content=user_prompt),
    ]
    invoke = getattr(model, "invoke", None)
    if callable(invoke):
        try:
            if telemetry is not None:
                with telemetry.invocation(
                    role="file_summary",
                    agent="file_summary",
                    stream=stream,
                    project=project,
                    entrypoint=stream,
                    stage=stage,
                ):
                    response = telemetry.invoke_model(
                        model,
                        messages,
                        agent="file_summary",
                        stream=stream,
                        project=project,
                        role="file_summary",
                        record_fields={"stage": stage},
                    )
            else:
                response = invoke(messages)
            return message_text(response)
        except Exception:  # noqa: BLE001 - LLM failure degrades to fallback
            if telemetry is not None:
                telemetry.log(
                    "llm_fallback",
                    agent="file_summary",
                    stream=stream,
                    project=project,
                    role="file_summary",
                    stage=stage,
                    reason="llm_error",
                )
            try:
                response = invoke(f"{system_prompt}\n\n{user_prompt}")
                return message_text(response)
            except Exception:  # noqa: BLE001 - LLM failure degrades to fallback
                return None
    if callable(model):
        try:
            response = model(f"{system_prompt}\n\n{user_prompt}")
            return message_text(response)
        except Exception:  # noqa: BLE001 - LLM failure degrades to fallback
            return None
    return None


@dataclass
class FileMemoryBatchResult:
    """Outcome of authoring file memories for a batch of files."""

    results: List[FileMemoryChunk] = field(default_factory=list)
    memory_ids: List[str] = field(default_factory=list)
    logs: List[str] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.results)


class FileMemoryAgent:
    """Authors and optionally persists semantic file and folder memories."""

    def __init__(
        self,
        model: Any = None,
        *,
        memory_store: Any = None,
        project: str = "default",
        scan_config: Optional[ScanConfig] = None,
        persist_memories: bool = True,
        max_content_chars: int = 8_000,
        embedder: Optional[EmbeddingCallable] = None,
        embed_on_persist: bool = True,
        telemetry: Optional[Any] = None,
        stream: str = "memory",
    ) -> None:
        self._model = model
        self._memory_store = memory_store
        self._project = project
        self._scan_config = scan_config or ScanConfig()
        self._persist = persist_memories
        self._max_content_chars = max_content_chars
        self._role_prompt: Optional[str] = None
        self._embedder = embedder
        self._embed_on_persist = embed_on_persist
        self._model_name: Optional[str] = None
        self._telemetry = telemetry
        self._stream = stream or "memory"

    @property
    def project(self) -> str:
        return self._project

    def with_project(self, project: str) -> "FileMemoryAgent":
        """Return an agent instance bound to another project name."""
        return FileMemoryAgent(
            self._model,
            memory_store=self._memory_store,
            project=project,
            scan_config=self._scan_config,
            persist_memories=self._persist,
            max_content_chars=self._max_content_chars,
            embedder=self._embedder,
            embed_on_persist=self._embed_on_persist,
            telemetry=self._telemetry,
            stream=self._stream,
        )

    @property
    def scan_config(self) -> ScanConfig:
        return self._scan_config

    # -- model invocation ------------------------------------------------

    @property
    def role_prompt(self) -> str:
        """The ``file_summary`` role prompt sent first to the model."""
        if self._role_prompt is None:
            try:
                self._role_prompt = load_role_prompt(FILE_SUMMARY_ROLE_FILE)
            except OSError:
                self._role_prompt = ""
        return self._role_prompt

    def _invoke(self, prompt: str, *, stage: str = "file_memory") -> Optional[str]:
        return _call_model(
            self._model,
            self.role_prompt,
            prompt,
            telemetry=self._telemetry,
            project=self._project,
            stream=self._stream,
            stage=stage,
        )

    # -- embeddings ------------------------------------------------------

    def _embed(self, text: str) -> Optional[list[float]]:
        """Best-effort embedding for persisted memory content."""
        if not self._embed_on_persist:
            return None
        embedder = self._embedder or default_embedder()
        try:
            vector = embedder(text)
        except Exception:  # noqa: BLE001 - embeddings must never fail ingestion
            return None
        if not vector:
            return None
        return [float(value) for value in vector]

    def _embedding_kwargs(self, text: str) -> Dict[str, Any]:
        vector = self._embed(text)
        if vector is None:
            return {}
        return {"embedding": vector}

    # -- file memory -----------------------------------------------------

    def create_file_chunk(
        self,
        path: str,
        content: str,
        *,
        language: str = "text",
        dependencies: Optional[Sequence[str]] = None,
        api: Optional[Sequence[Dict[str, Any]]] = None,
        fallback_summary: str = "",
        size_bytes: Optional[int] = None,
        is_binary: Optional[bool] = None,
    ) -> FileMemoryChunk:
        """Author a single :class:`FileMemoryChunk` for a file's contents.

        The summarizer reply is stored verbatim in ``chunk.content``. Only
        SQLite-mapped fields (summary, tags, metadata) are derived
        deterministically.
        """
        dependencies = list(dependencies or [])
        api = [dict(item) for item in (api or []) if isinstance(item, dict)]

        prompt = build_file_memory_prompt(
            path,
            content,
            language=language,
            dependencies=dependencies,
            api=api,
            size_bytes=size_bytes,
            is_binary=is_binary,
            max_content_chars=self._max_content_chars,
        )
        reply = self._invoke(prompt, stage="file_memory")
        if reply is not None and reply.strip():
            return FileMemoryChunk(
                path=path,
                name=path.rsplit("/", 1)[-1] or path,
                description=fallback_summary or f"{language} file {Path(path).name}",
                dependencies=dependencies,
                api=api,
                language=language,
                tags=["file-memory", language, path],
                content=reply,
                source="llm",
            )
        return self._fallback_file_chunk(
            path,
            language=language,
            dependencies=dependencies,
            api=api,
            summary=fallback_summary,
        )

    @staticmethod
    def _fallback_file_chunk(
        path: str,
        *,
        language: str,
        dependencies: Sequence[str],
        api: Sequence[Dict[str, Any]],
        summary: str,
    ) -> FileMemoryChunk:
        chunk = FileMemoryChunk(
            path=path,
            name=path.rsplit("/", 1)[-1] or path,
            description=summary or f"{language} file {Path(path).name}",
            dependencies=list(dependencies),
            api=[dict(item) for item in api],
            language=language,
            tags=["file-memory", language, path],
            source="fallback",
        )
        chunk.content = render_fallback_file_content(chunk)
        return chunk

    def analyze(self, path: str, text: str, language: str) -> FileAnalysis:
        """Run deterministic extraction for a file, degrading on errors."""
        return self._analyze(path, text, language)

    def author_file_memory(
        self,
        path: str,
        text: str,
        *,
        language: str = "text",
        project: Optional[str] = None,
        size_bytes: Optional[int] = None,
        is_binary: Optional[bool] = None,
    ) -> FileMemoryChunk:
        """Analyze, author, and persist a file memory in one call."""
        analysis = self._analyze(path, text, language)
        chunk = self.create_file_chunk(
            path,
            text,
            language=language,
            dependencies=analysis.dependencies,
            api=analysis.api,
            fallback_summary=analysis.summary,
            size_bytes=size_bytes,
            is_binary=is_binary,
        )
        self.persist_file_chunk(chunk, project=project)
        return chunk

    # -- folder memory ---------------------------------------------------

    def create_folder_chunk(
        self,
        path: str,
        *,
        child_folders: Sequence[Dict[str, Any]] = (),
        child_files: Sequence[Dict[str, Any]] = (),
        files: Sequence[str] = (),
        folders: Sequence[str] = (),
        file_count: int = 0,
    ) -> FolderMemoryChunk:
        """Author a :class:`FolderMemoryChunk` from child memory summaries.

        The summarizer reply is stored verbatim in ``chunk.content``. Only
        SQLite-mapped fields (summary, metadata) are derived deterministically.
        """
        prompt = build_folder_memory_prompt(
            path,
            child_folders=child_folders,
            child_files=child_files,
        )
        fallback = (
            f"{path or 'repository root'}: {len(child_files)} file(s), "
            f"{len(child_folders)} subfolder(s)"
        )
        reply = self._invoke(prompt, stage="folder_memory")
        if reply is not None and reply.strip():
            return FolderMemoryChunk(
                path=path,
                name=path.rsplit("/", 1)[-1] if path else "repository root",
                description=fallback,
                files=list(files),
                folders=list(folders),
                file_count=file_count,
                content=reply,
                source="llm",
            )
        chunk = FolderMemoryChunk(
            path=path,
            name=path.rsplit("/", 1)[-1] if path else "repository root",
            description=fallback,
            files=list(files),
            folders=list(folders),
            file_count=file_count,
            source="fallback",
        )
        chunk.content = render_fallback_folder_content(chunk)
        return chunk

    # -- persistence -----------------------------------------------------

    def persist_file_chunk(
        self,
        chunk: FileMemoryChunk,
        *,
        project: Optional[str] = None,
    ) -> Optional[str]:
        """Persist a file chunk into the memory store, returning its memory id."""
        if not self._persist or self._memory_store is None:
            return None
        resolved_project = project or self._project
        content = chunk.content or render_fallback_file_content(chunk)
        created = self._memory_store.create_memory(
            content,
            project=resolved_project,
            memory_type="file",
            scope="project",
            category="file",
            summary=chunk.description or chunk.path,
            tags=list(chunk.tags) or ["file-memory", chunk.language, chunk.path],
            metadata={
                "kind": "file_memory",
                "path": chunk.path,
                "name": chunk.name,
                "language": chunk.language,
                "dependencies": list(chunk.dependencies),
                "api": list(chunk.api),
                "source": chunk.source,
            },
            provenance={
                "source_type": "agent",
                "project": resolved_project,
                "log_stream": "repo_ingestion",
                "raw_excerpt": chunk.path,
            },
            reason=f"Ingested file memory for '{chunk.path}'.",
            actor="repo_ingestion",
            **self._embedding_kwargs(content),
        )
        return str(created["id"])

    def persist_folder_chunk(
        self,
        chunk: FolderMemoryChunk,
        *,
        project: Optional[str] = None,
    ) -> Optional[str]:
        """Persist a folder chunk into the memory store, returning its memory id."""
        if not self._persist or self._memory_store is None:
            return None
        resolved_project = project or self._project
        content = chunk.content or render_fallback_folder_content(chunk)
        created = self._memory_store.create_memory(
            content,
            project=resolved_project,
            memory_type="folder",
            scope="project",
            category="folder",
            summary=chunk.description or (chunk.path or "repository root"),
            tags=["folder-memory", chunk.path or "root"],
            metadata={
                "kind": "folder_memory",
                "path": chunk.path,
                "name": chunk.name,
                "files": list(chunk.files),
                "folders": list(chunk.folders),
                "file_count": chunk.file_count,
                "source": chunk.source,
            },
            provenance={
                "source_type": "agent",
                "project": resolved_project,
                "log_stream": "repo_ingestion",
                "raw_excerpt": chunk.path or "repository root",
            },
            reason=f"Ingested folder memory for '{chunk.path or 'repository root'}'.",
            actor="repo_ingestion",
            **self._embedding_kwargs(content),
        )
        return str(created["id"])

    # -- single-file helper ----------------------------------------------

    def create_for_scanned_file(
        self,
        scanned: ScannedFile,
        *,
        project: Optional[str] = None,
    ) -> Optional[FileMemoryChunk]:
        """Read, analyze, author, and persist a memory for one scanned file."""
        try:
            raw = scanned.absolute_path.read_bytes()
        except OSError:
            return None
        binary = is_binary_bytes(raw)
        text = "" if binary else raw.decode("utf-8", errors="replace")
        analysis = self._analyze(scanned.path, text, scanned.language)
        chunk = self.create_file_chunk(
            scanned.path,
            text,
            language=scanned.language,
            dependencies=analysis.dependencies,
            api=analysis.api,
            fallback_summary=analysis.summary,
            size_bytes=len(raw),
            is_binary=binary,
        )
        self.persist_file_chunk(chunk, project=project)
        return chunk

    @staticmethod
    def _analyze(path: str, text: str, language: str) -> FileAnalysis:
        try:
            return analyze_file(path, text, language)
        except Exception:  # noqa: BLE001 - extraction must not fail ingestion
            return FileAnalysis(summary=f"{language} file {Path(path).name}")

    # -- convenience wrappers --------------------------------------------

    def create_chunks_for_files(
        self,
        root: str | Path,
        relative_paths: Sequence[str],
        *,
        project: Optional[str] = None,
    ) -> FileMemoryBatchResult:
        """Author memories for an explicit list of repository-relative paths."""
        root_path = Path(root).expanduser().resolve()
        batch = FileMemoryBatchResult()
        for relative_path in relative_paths:
            absolute = (root_path / relative_path).resolve()
            try:
                absolute.relative_to(root_path)
            except ValueError:
                batch.logs.append(f"Skipped '{relative_path}': escapes repository root.")
                continue
            if not absolute.is_file():
                batch.logs.append(f"Skipped '{relative_path}': not a file.")
                continue
            scanned = ScannedFile(
                path=absolute.relative_to(root_path).as_posix(),
                absolute_path=absolute,
                size_bytes=absolute.stat().st_size,
                language=detect_language(absolute),
            )
            chunk = self.create_for_scanned_file(scanned, project=project)
            if chunk is None:
                batch.logs.append(
                    f"Skipped '{relative_path}': binary, oversized, or unreadable."
                )
                continue
            batch.results.append(chunk)
        batch.logs.append(
            f"Created {batch.count} file memory chunk(s) for '{root_path}'."
        )
        return batch

    def create_chunks_for_repository(
        self,
        root: str | Path,
        *,
        project: Optional[str] = None,
    ) -> FileMemoryBatchResult:
        """Walk ``root`` and author a memory for every eligible file."""
        root_path = Path(root).expanduser().resolve()
        _, scanned_files, _ = scan_repository(root_path, self._scan_config)
        relative_paths = [scanned.path for scanned in scanned_files]
        return self.create_chunks_for_files(
            root_path, relative_paths, project=project
        )


def create_file_memory_chunks(
    root: str | Path,
    *,
    model: Any = None,
    memory_store: Any = None,
    project: str = "default",
    persist_memories: bool = True,
    scan_config: Optional[ScanConfig] = None,
    telemetry: Optional[Any] = None,
    stream: str = "memory",
) -> FileMemoryBatchResult:
    """Convenience wrapper: author memories for every file under ``root``."""
    agent = FileMemoryAgent(
        model=model,
        memory_store=memory_store,
        project=project,
        scan_config=scan_config,
        persist_memories=persist_memories,
        telemetry=telemetry,
        stream=stream,
    )
    return agent.create_chunks_for_repository(root, project=project)
