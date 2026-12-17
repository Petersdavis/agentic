"""Deterministic repository snapshot ingestion.

``RepositoryIngestionAgent`` performs the non-LLM portion of ingestion:
scanning the tree and extracting per-file dependency/API hints into a
:class:`RepositorySnapshot`. Semantic file and folder memories are authored
by :class:`repository_ingestion.file_memory_agent.FileMemoryAgent` and are
coordinated by the ``repo_ingestion`` LangGraph pipeline.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from repository_ingestion.extractors import FileAnalysis, analyze_file
from repository_ingestion.scanner import (
    ScanConfig,
    ScannedFile,
    detect_language,
    scan_repository,
)
from repository_ingestion.types import FileRecord, RepositorySnapshot, parent_folder


@dataclass
class IngestionResult:
    """Outcome of a single :meth:`RepositoryIngestionAgent.ingest` call."""

    snapshot: RepositorySnapshot
    memory_ids: List[str] = field(default_factory=list)
    logs: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "snapshot": self.snapshot.to_dict(),
            "memory_ids": list(self.memory_ids),
            "logs": list(self.logs),
        }


class RepositoryIngestionAgent:
    """Builds deterministic repository snapshots from disk."""

    def __init__(
        self,
        *,
        project: str = "default",
        scan_config: Optional[ScanConfig] = None,
        telemetry: Optional[Any] = None,
    ) -> None:
        self._project = project
        self._scan_config = scan_config or ScanConfig()
        self._telemetry = telemetry

    @property
    def project(self) -> str:
        return self._project

    @property
    def scan_config(self) -> ScanConfig:
        return self._scan_config

    def ingest(
        self,
        root: str | Path,
        *,
        project: Optional[str] = None,
    ) -> IngestionResult:
        """Scan ``root`` and return an :class:`IngestionResult`."""
        snapshot = self.build_snapshot(root)
        log = (
            f"Ingested {len(snapshot.files)} file(s) and "
            f"{len(snapshot.folders)} folder(s) from {snapshot.root}."
        )
        self._log(log)
        return IngestionResult(snapshot=snapshot, logs=[log])

    def build_snapshot(self, root: str | Path) -> RepositorySnapshot:
        """Walk ``root`` and return a populated :class:`RepositorySnapshot`."""
        root_path = Path(root).expanduser().resolve()
        scanned_folders, scanned_files, skipped = scan_repository(
            root_path, self._scan_config
        )
        records: List[FileRecord] = []
        for scanned in scanned_files:
            record = self.build_file_record(scanned)
            if record is not None:
                records.append(record)
        return RepositorySnapshot(
            root=str(root_path),
            files=records,
            folders=[folder.path for folder in scanned_folders],
            skipped=list(skipped),
            ingested_at=_utc_now_iso(),
        )

    def build_file_record(self, scanned: ScannedFile) -> Optional[FileRecord]:
        """Read and analyze one scanned file into a :class:`FileRecord`."""
        try:
            raw = scanned.absolute_path.read_bytes()
        except OSError:
            return None

        if b"\x00" in raw[:4096]:
            return FileRecord(
                path=scanned.path,
                name=Path(scanned.path).name,
                folder=parent_folder(scanned.path),
                language=scanned.language,
                size_bytes=scanned.size_bytes,
                summary=f"Binary {scanned.language} file {Path(scanned.path).name}",
                is_binary=True,
            )

        text = raw.decode("utf-8", errors="replace")
        line_count = text.count("\n") + (
            1 if text and not text.endswith("\n") else 0
        )
        analysis = self._analyze(scanned.path, text, scanned.language)
        return FileRecord(
            path=scanned.path,
            name=Path(scanned.path).name,
            folder=parent_folder(scanned.path),
            language=scanned.language,
            size_bytes=scanned.size_bytes,
            line_count=line_count,
            dependencies=list(analysis.dependencies),
            api=[dict(item) for item in analysis.api],
            summary=analysis.summary,
            too_large=line_count > self._scan_config.max_file_lines,
        )

    def analyze_path(self, root: str | Path, relative_path: str) -> Optional[FileRecord]:
        """Analyze a single repository-relative path."""
        root_path = Path(root).expanduser().resolve()
        absolute = (root_path / relative_path).resolve()
        try:
            absolute.relative_to(root_path)
        except ValueError:
            raise ValueError(
                f"Path '{relative_path}' escapes repository root '{root_path}'."
            )
        if not absolute.is_file():
            return None
        scanned = ScannedFile(
            path=absolute.relative_to(root_path).as_posix(),
            absolute_path=absolute,
            size_bytes=absolute.stat().st_size,
            language=detect_language(absolute),
        )
        return self.build_file_record(scanned)

    @staticmethod
    def _analyze(path: str, text: str, language: str) -> FileAnalysis:
        try:
            return analyze_file(path, text, language)
        except Exception:  # noqa: BLE001 - extraction must not fail ingestion
            return FileAnalysis(summary=f"{language} file {Path(path).name}")

    def _log(self, message: str) -> None:
        if self._telemetry is None:
            return
        try:
            self._telemetry.log_memory(message)
        except Exception:  # noqa: BLE001 - telemetry is best effort
            pass


def ingest_repository(
    root: str | Path,
    *,
    project: str = "default",
    scan_config: Optional[ScanConfig] = None,
) -> IngestionResult:
    """Convenience wrapper: scan ``root`` with a default-configured agent."""
    agent = RepositoryIngestionAgent(project=project, scan_config=scan_config)
    return agent.ingest(root, project=project)


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"
    )
