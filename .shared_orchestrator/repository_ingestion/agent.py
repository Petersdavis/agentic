"""Repository ingestion agent: walk a repo and load it into orchestrator memory.

The agent is the single entry point for turning a repository on disk into an
in-memory :class:`~repository_ingestion.types.RepositorySnapshot` and, optionally,
into durable orchestrator memories (one ``file``-category memory per ingested
file, plus a repository-level summary memory).

Design notes
------------
* Ingestion never imports or executes repository code — Python is parsed with
  :mod:`ast`, everything else with regular expressions.
* Memory persistence is best-effort: when no :class:`MemorySubsystem` is
  supplied the snapshot is still produced and returned.
* The agent is deterministic: the same tree yields the same snapshot ordering
  (folders and files sorted by repository-relative path).
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from repository_ingestion.extractors import FileAnalysis, analyze_file
from repository_ingestion.scanner import (
    ScanConfig,
    ScannedFile,
    detect_language,
    scan_repository,
)
from repository_ingestion.types import FileRecord, FolderRecord, RepositorySnapshot


@dataclass
class IngestionResult:
    """Outcome of a single :meth:`RepositoryIngestionAgent.ingest` call."""

    snapshot: RepositorySnapshot
    memory_ids: List[str] = field(default_factory=list)
    """Memory ids created for ingested files (empty when memory is disabled)."""

    summary_memory_id: Optional[str] = None
    """Memory id of the repository-level summary memory, when created."""

    logs: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        """Return a JSON-serializable mapping of the ingestion outcome."""
        return {
            "snapshot": self.snapshot.to_dict(),
            "memory_ids": list(self.memory_ids),
            "summary_memory_id": self.summary_memory_id,
            "logs": list(self.logs),
        }


class RepositoryIngestionAgent:
    """Ingests a repository into memory: files, folders, deps, exports, summaries."""

    def __init__(
        self,
        memory_subsystem: Optional[Any] = None,
        *,
        project: Optional[str] = None,
        scan_config: Optional[ScanConfig] = None,
        persist_memories: bool = True,
        telemetry: Optional[Any] = None,
    ) -> None:
        self.memory = memory_subsystem
        self.project = project
        self.scan_config = scan_config or ScanConfig()
        self.persist_memories = persist_memories
        self.telemetry = telemetry

    # -- public API ------------------------------------------------------
    def ingest(
        self,
        root: str | Path,
        *,
        project: Optional[str] = None,
        persist_memories: Optional[bool] = None,
    ) -> IngestionResult:
        """Ingest the repository at ``root`` and return an :class:`IngestionResult`."""
        root_path = Path(root).resolve()
        snapshot = self.build_snapshot(root_path)
        logs = [
            f"[Repository Ingestion] Ingested {len(snapshot.files)} file(s) and "
            f"{len(snapshot.folders)} folder(s) from {snapshot.root}."
        ]

        should_persist = self.persist_memories if persist_memories is None else persist_memories
        memory_ids: List[str] = []
        summary_memory_id: Optional[str] = None
        if should_persist and self.memory is not None:
            memory_ids, summary_memory_id = self.persist_snapshot(
                snapshot, project=project
            )
            logs.append(
                f"[Repository Ingestion] Persisted {len(memory_ids)} file memory record(s) "
                f"and summary memory '{summary_memory_id}'."
            )
        elif should_persist:
            logs.append(
                "[Repository Ingestion] No memory subsystem configured; snapshot kept in memory only."
            )

        if self.telemetry is not None:
            try:
                self.telemetry.log_memory(logs[-1])
            except Exception:  # noqa: BLE001 - telemetry is best effort
                pass

        return IngestionResult(
            snapshot=snapshot,
            memory_ids=memory_ids,
            summary_memory_id=summary_memory_id,
            logs=logs,
        )

    def build_snapshot(self, root: str | Path) -> RepositorySnapshot:
        """Walk ``root`` and build a :class:`RepositorySnapshot` without touching memory."""
        root_path = Path(root).resolve()
        scanned_folders, scanned_files, skipped = scan_repository(root_path, self.scan_config)

        records: List[FileRecord] = []
        for scanned in scanned_files:
            record = self._build_file_record(scanned)
            if record is not None:
                records.append(record)

        folder_records = self._build_folder_records(scanned_folders, records)
        return RepositorySnapshot(
            root=str(root_path),
            files=records,
            folders=folder_records,
            skipped=list(skipped),
            ingested_at=_utc_now_iso(),
        )

    def ingest_file(self, root: str | Path, relative_path: str) -> Optional[FileRecord]:
        """Ingest a single file, returning its :class:`FileRecord` (or ``None`` if skipped)."""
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
        scanned = ScannedFile(
            path=absolute.relative_to(root_path).as_posix(),
            absolute_path=absolute,
            size_bytes=size,
            language=detect_language(absolute),
        )
        return self._build_file_record(scanned)

    # -- memory persistence ---------------------------------------------
    def persist_snapshot(
        self,
        snapshot: RepositorySnapshot,
        *,
        project: Optional[str] = None,
    ) -> Tuple[List[str], Optional[str]]:
        """Persist one memory per file plus a repository summary memory."""
        if self.memory is None:
            return [], None

        resolved_project = project or self.project or Path(snapshot.root).name or "default"
        memory_ids: List[str] = []
        for record in snapshot.files:
            created = self.memory.store_memory(
                self.file_memory_content(record),
                project=resolved_project,
                scope="project",
                category="file",
                summary=record.summary or record.path,
                tags=["repository-ingestion", record.language, record.path],
                metadata={
                    "kind": "repository_file",
                    "path": record.path,
                    "language": record.language,
                    "dependencies": list(record.dependencies),
                    "exports": list(record.exports),
                    "size_bytes": record.size_bytes,
                },
                provenance={
                    "source_type": "agent",
                    "project": resolved_project,
                    "log_stream": "repository_ingestion",
                    "raw_excerpt": record.path,
                },
                reason=f"Ingested repository file '{record.path}'.",
                actor="repository_ingestion_agent",
            )
            memory_ids.append(str(created["id"]))

        summary = self.memory.store_memory(
            self.summary_memory_content(snapshot),
            project=resolved_project,
            scope="project",
            category="architecture",
            summary=f"Repository snapshot of {Path(snapshot.root).name}",
            tags=["repository-ingestion", "snapshot"],
            metadata={"kind": "repository_snapshot", "stats": snapshot.stats()},
            provenance={
                "source_type": "agent",
                "project": resolved_project,
                "log_stream": "repository_ingestion",
                "raw_excerpt": snapshot.root,
            },
            reason="Repository-level ingestion summary.",
            actor="repository_ingestion_agent",
        )
        return memory_ids, str(summary["id"])

    def file_memory_content(self, record: FileRecord) -> str:
        """Render the memory content string for a single :class:`FileRecord`."""
        lines = [
            f"File: {record.path}",
            f"Language: {record.language}",
            f"Purpose: {record.summary or 'unknown'}",
        ]
        if record.dependencies:
            lines.append(f"Dependencies: {', '.join(record.dependencies)}")
        if record.exports:
            lines.append(f"Exports: {', '.join(record.exports)}")
        return "\n".join(lines)

    def summary_memory_content(self, snapshot: RepositorySnapshot) -> str:
        """Render the repository-level summary memory content."""
        stats = snapshot.stats()
        languages = ", ".join(
            f"{language}={count}" for language, count in stats["languages"].items()
        )
        lines = [
            f"Repository: {snapshot.root}",
            f"Files: {stats['file_count']}",
            f"Folders: {stats['folder_count']}",
            f"Languages: {languages or 'none'}",
        ]
        top_level = sorted(
            {record.path.split("/", 1)[0] for record in snapshot.files}
        )
        if top_level:
            lines.append(f"Top-level entries: {', '.join(top_level)}")
        return "\n".join(lines)

    # -- helpers ---------------------------------------------------------
    def _resolve_project(self, root: Path, project: Optional[str]) -> str:
        """Resolve the memory project name for an ingested repository."""
        return project or self.project or root.name or "default"

    def _analyze(self, path: str, text: str, language: str) -> FileAnalysis:
        """Analyze a file's text, degrading gracefully on extractor failures."""
        try:
            return analyze_file(path, text, language)
        except Exception:  # noqa: BLE001 - ingestion must never fail on one file
            return FileAnalysis(summary=f"{language} file {Path(path).name}")

    def _build_file_record(self, scanned: ScannedFile) -> Optional[FileRecord]:
        """Read and analyze a scanned file into a :class:`FileRecord`."""
        try:
            raw = scanned.absolute_path.read_bytes()
        except OSError:
            return None

        is_binary = b"\x00" in raw[:4096]
        if is_binary:
            return FileRecord(
                path=scanned.path,
                name=Path(scanned.path).name,
                folder=_parent_folder(scanned.path),
                language=scanned.language,
                size_bytes=scanned.size_bytes,
                line_count=0,
                summary=f"Binary {scanned.language} file {Path(scanned.path).name}",
                is_binary=True,
            )

        text = raw.decode("utf-8", errors="replace")
        analysis = self._analyze(scanned.path, text, scanned.language)
        return FileRecord(
            path=scanned.path,
            name=Path(scanned.path).name,
            folder=_parent_folder(scanned.path),
            language=scanned.language,
            size_bytes=scanned.size_bytes,
            line_count=text.count("\n") + (1 if text and not text.endswith("\n") else 0),
            dependencies=list(analysis.dependencies),
            exports=list(analysis.exports),
            summary=analysis.summary,
            docstring=analysis.docstring,
            symbols=list(analysis.symbols),
        )

    def _build_folder_records(
        self,
        folders: Sequence[Any],
        files: Sequence[FileRecord],
    ) -> List[FolderRecord]:
        """Build :class:`FolderRecord` entries with child lists and summaries."""
        by_folder: Dict[str, List[FileRecord]] = {}
        for record in files:
            by_folder.setdefault(record.folder, []).append(record)

        folder_paths = {folder.path for folder in folders}
        records: List[FolderRecord] = []
        for folder in folders:
            path = folder.path
            direct_files = sorted(record.path for record in by_folder.get(path, []))
            child_folders = sorted(
                candidate
                for candidate in folder_paths
                if candidate and _parent_folder(candidate) == path
            )
            subtree_count = sum(
                1
                for record in files
                if path == "" or record.path.startswith(path + "/")
            )
            records.append(
                FolderRecord(
                    path=path,
                    name=Path(path).name if path else Path(folder.absolute_path).name,
                    files=direct_files,
                    folders=child_folders,
                    file_count=subtree_count,
                    summary=_folder_summary(path, direct_files, child_folders, subtree_count),
                )
            )
        records.sort(key=lambda record: record.path)
        return records


def _parent_folder(path: str) -> str:
    """Return the repository-relative parent folder of ``path`` (``""`` for root)."""
    if "/" not in path:
        return ""
    return path.rsplit("/", 1)[0]


def _folder_summary(
    path: str,
    direct_files: Sequence[str],
    child_folders: Sequence[str],
    subtree_count: int,
) -> str:
    """Build a one-line purpose summary for a folder record."""
    label = path or "repository root"
    parts = [f"{label}: {len(direct_files)} file(s)"]
    if child_folders:
        parts.append(f"{len(child_folders)} subfolder(s)")
    parts.append(f"{subtree_count} file(s) in subtree")
    return ", ".join(parts)


def _utc_now_iso() -> str:
    """Return the current UTC time as an ISO-8601 string."""
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def ingest_repository(
    root: str | Path,
    *,
    memory_subsystem: Optional[Any] = None,
    project: Optional[str] = None,
    persist_memories: bool = True,
    scan_config: Optional[ScanConfig] = None,
) -> IngestionResult:
    """Convenience wrapper: ingest ``root`` with a default-configured agent."""
    agent = RepositoryIngestionAgent(
        memory_subsystem=memory_subsystem,
        project=project,
        scan_config=scan_config,
        persist_memories=persist_memories,
    )
    return agent.ingest(root, project=project, persist_memories=persist_memories)
