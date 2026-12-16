"""LLM agent that parses each file's contents into a memory chunk.

The :class:`FileMemoryAgent` is the LLM-backed counterpart to the deterministic
:class:`~repository_ingestion.agent.RepositoryIngestionAgent`.  For every file
it:

1. reads the file's contents (skipping binaries and oversized files),
2. renders a bounded prompt (:mod:`repository_ingestion.file_memory_prompt`),
3. asks an LLM to return a structured JSON description of the file,
4. parses the reply into a :class:`FileMemoryChunk` carrying the file's path,
   dependencies, exports and summary, and
5. optionally persists the chunk into the orchestrator memory store.

Design notes
------------
* The LLM is injected (``model``) so tests can supply a deterministic fake and
  the runtime can supply a role-configured chat model.  When no model is
  available the agent degrades to a deterministic fallback chunk built from the
  extractor hints, so ingestion never fails on a missing API key.
* The agent never imports or executes repository code.
* Persistence is best-effort: when no :class:`memory.MemorySubsystem` is
  supplied the chunk is still produced and returned.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from repository_ingestion.extractors import analyze_file
from repository_ingestion.file_memory_prompt import (
    build_file_memory_prompt,
    parse_file_memory_response,
    render_chunk_content,
)
from repository_ingestion.file_memory_types import FileMemoryChunk, FileMemoryResult
from repository_ingestion.scanner import ScanConfig, detect_language, scan_repository


#: A callable that takes a prompt string and returns the model's raw reply.
ModelCallable = Callable[[str], str]


@dataclass
class FileMemoryBatchResult:
    """Outcome of creating memory chunks for a batch of files."""

    results: List[FileMemoryResult] = field(default_factory=list)
    logs: List[str] = field(default_factory=list)

    @property
    def chunks(self) -> List[FileMemoryChunk]:
        """Return the chunks produced for every file in the batch."""
        return [result.chunk for result in self.results]

    @property
    def memory_ids(self) -> List[str]:
        """Return the memory ids of every persisted chunk."""
        return [r.memory_id for r in self.results if r.memory_id]

    def to_dict(self) -> Dict[str, Any]:
        """Return a JSON-serializable mapping of the batch outcome."""
        return {
            "results": [result.to_dict() for result in self.results],
            "logs": list(self.logs),
        }


class FileMemoryAgent:
    """Parses file contents with an LLM to create one memory chunk per file."""

    def __init__(
        self,
        memory_subsystem: Optional[Any] = None,
        *,
        model: Optional[ModelCallable] = None,
        project: Optional[str] = None,
        scan_config: Optional[ScanConfig] = None,
        persist_memories: bool = True,
        telemetry: Optional[Any] = None,
        max_content_chars: int = 8000,
    ) -> None:
        self.memory = memory_subsystem
        self.model = model
        self.project = project
        self.scan_config = scan_config or ScanConfig()
        self.persist_memories = persist_memories
        self.telemetry = telemetry
        self.max_content_chars = max_content_chars

    # -- public API ------------------------------------------------------
    def create_chunk(
        self,
        path: str,
        content: str,
        *,
        language: str = "text",
        dependencies: Optional[Sequence[str]] = None,
        exports: Optional[Sequence[str]] = None,
        fallback_summary: str = "",
    ) -> FileMemoryChunk:
        """Create a single :class:`FileMemoryChunk` from a file's contents."""
        deps = list(dependencies or [])
        exps = list(exports or [])

        prompt = build_file_memory_prompt(
            path,
            content,
            language=language,
            dependencies=deps,
            exports=exps,
            max_content_chars=self.max_content_chars,
        )
        raw_reply = self._invoke_model(prompt)
        if raw_reply is not None:
            chunk = parse_file_memory_response(
                raw_reply,
                path=path,
                language=language,
                fallback_dependencies=deps,
                fallback_exports=exps,
                fallback_summary=fallback_summary,
            )
            if chunk is not None:
                return chunk

        return self._fallback_chunk(
            path,
            language=language,
            dependencies=deps,
            exports=exps,
            summary=fallback_summary,
        )

    def create_chunk_for_file(
        self,
        root: str | Path,
        relative_path: str,
        *,
        project: Optional[str] = None,
    ) -> Optional[FileMemoryResult]:
        """Read ``relative_path`` under ``root`` and create (and persist) its chunk."""
        root_path = Path(root).resolve()
        absolute = (root_path / relative_path).resolve()
        try:
            absolute.relative_to(root_path)
        except ValueError:
            raise ValueError(
                f"Path '{relative_path}' escapes repository root '{root_path}'."
            )
        if not absolute.is_file():
            return None
        try:
            size = absolute.stat().st_size
        except OSError:
            return None
        if size > self.scan_config.max_file_bytes:
            return None

        try:
            raw = absolute.read_bytes()
        except OSError:
            return None
        if b"\x00" in raw[:4096]:
            # Binary files carry no parseable contents; skip them.
            return None

        text = raw.decode("utf-8", errors="replace")
        rel = absolute.relative_to(root_path).as_posix()
        language = detect_language(absolute)
        analysis = self._analyze(rel, text, language)

        chunk = self.create_chunk(
            rel,
            text,
            language=language,
            dependencies=analysis.dependencies,
            exports=analysis.exports,
            fallback_summary=analysis.summary,
        )
        memory_id = self.persist_chunk(chunk, project=project)
        return FileMemoryResult(
            chunk=chunk,
            memory_id=memory_id,
            persisted=memory_id is not None,
        )

    def create_chunks_for_files(
        self,
        root: str | Path,
        relative_paths: Sequence[str],
        *,
        project: Optional[str] = None,
    ) -> FileMemoryBatchResult:
        """Create memory chunks for every path in ``relative_paths``."""
        root_path = Path(root).resolve()
        resolved_project = self._resolve_project(root_path, project)
        batch = FileMemoryBatchResult()
        for relative_path in relative_paths:
            result = self.create_chunk_for_file(
                root_path, relative_path, project=resolved_project
            )
            if result is None:
                batch.logs.append(
                    f"[File Memory] Skipped '{relative_path}' (missing, binary, or too large)."
                )
                continue
            batch.results.append(result)
        batch.logs.append(
            f"[File Memory] Created {len(batch.results)} file memory chunk(s) "
            f"for project '{resolved_project}'."
        )
        self._log(batch.logs[-1])
        return batch

    def create_chunks_for_repository(
        self,
        root: str | Path,
        *,
        project: Optional[str] = None,
    ) -> FileMemoryBatchResult:
        """Walk ``root`` and create a memory chunk for every ingestible file."""
        root_path = Path(root).resolve()
        _, scanned_files, _ = scan_repository(root_path, self.scan_config)
        relative_paths = [scanned.path for scanned in scanned_files]
        return self.create_chunks_for_files(
            root_path, relative_paths, project=project
        )

    # -- persistence -----------------------------------------------------
    def persist_chunk(
        self,
        chunk: FileMemoryChunk,
        *,
        project: Optional[str] = None,
    ) -> Optional[str]:
        """Persist ``chunk`` into the memory store, returning its memory id."""
        if not self.persist_memories or self.memory is None:
            return None

        resolved_project = project or self.project or "default"
        content = chunk.content or render_chunk_content(chunk)
        metadata = {
            "kind": "file_memory_chunk",
            "path": chunk.path,
            "language": chunk.language,
            "dependencies": list(chunk.dependencies),
            "exports": list(chunk.exports),
            "source": chunk.source,
        }
        metadata.update(chunk.metadata or {})

        created = self.memory.store_memory(
            content,
            project=resolved_project,
            scope="project",
            category="file",
            summary=chunk.summary or chunk.path,
            tags=list(chunk.tags) or ["file-memory", chunk.language, chunk.path],
            metadata=metadata,
            provenance={
                "source_type": "agent",
                "project": resolved_project,
                "log_stream": "file_memory",
                "raw_excerpt": chunk.path,
            },
            reason=f"Created file memory chunk for '{chunk.path}'.",
            actor="file_memory_agent",
        )
        memory_id = str(created["id"])
        self._log(
            f"[File Memory] Persisted chunk for '{chunk.path}' as memory '{memory_id}'."
        )
        return memory_id

    # -- helpers ---------------------------------------------------------
    def _invoke_model(self, prompt: str) -> Optional[str]:
        """Invoke the configured model, returning its raw reply or ``None``."""
        if self.model is None:
            return None
        try:
            reply = self.model(prompt)
        except Exception:  # noqa: BLE001 - LLM failures degrade to fallback
            return None
        if reply is None:
            return None
        if hasattr(reply, "content"):
            return str(reply.content)
        return str(reply)

    def _fallback_chunk(
        self,
        path: str,
        *,
        language: str,
        dependencies: Sequence[str],
        exports: Sequence[str],
        summary: str,
    ) -> FileMemoryChunk:
        """Build a deterministic chunk when the LLM is unavailable or fails."""
        chunk = FileMemoryChunk(
            path=path,
            summary=summary or f"{language} file {Path(path).name}",
            dependencies=list(dependencies),
            exports=list(exports),
            language=language,
            tags=["file-memory", language, path],
            source="fallback",
        )
        chunk.content = render_chunk_content(chunk)
        return chunk

    def _resolve_project(self, root: Path, project: Optional[str]) -> str:
        """Resolve the memory project name for an ingested repository."""
        return project or self.project or root.name or "default"

    def _analyze(self, path: str, text: str, language: str):
        """Analyze a file's text, degrading gracefully on extractor failures."""
        try:
            return analyze_file(path, text, language)
        except Exception:  # noqa: BLE001 - ingestion must never fail on one file
            from repository_ingestion.extractors import FileAnalysis

            return FileAnalysis(summary=f"{language} file {Path(path).name}")

    def _log(self, message: str) -> None:
        """Emit ``message`` to telemetry (best effort)."""
        if self.telemetry is None:
            return
        try:
            self.telemetry.log_memory(message)
        except Exception:  # noqa: BLE001 - telemetry is best effort
            pass


def create_file_memory_chunks(
    root: str | Path,
    *,
    memory_subsystem: Optional[Any] = None,
    model: Optional[ModelCallable] = None,
    project: Optional[str] = None,
    persist_memories: bool = True,
    scan_config: Optional[ScanConfig] = None,
) -> FileMemoryBatchResult:
    """Convenience wrapper: create memory chunks for every file under ``root``."""
    agent = FileMemoryAgent(
        memory_subsystem=memory_subsystem,
        model=model,
        project=project,
        scan_config=scan_config,
        persist_memories=persist_memories,
    )
    return agent.create_chunks_for_repository(root, project=project)
