"""Repository ingestion agent package.

Public API::

    from repository_ingestion import (
        RepositoryIngestionAgent, IngestionResult, ingest_repository,
        RepositorySnapshot, FileRecord, FolderRecord,
        ScanConfig, analyze_file,
    )

The agent walks a repository, records every file and folder, and captures each
file's full path, dependency handles (imports), exports and a short purpose
summary.  When a :class:`memory.MemorySubsystem` is supplied the snapshot is
also persisted into orchestrator memory.
"""

from __future__ import annotations

from repository_ingestion.agent import (
    IngestionResult,
    RepositoryIngestionAgent,
    ingest_repository,
)
from repository_ingestion.extractors import FileAnalysis, analyze_file
from repository_ingestion.scanner import (
    DEFAULT_IGNORED_DIRS,
    DEFAULT_IGNORED_FILES,
    EXTENSION_LANGUAGE_MAP,
    ScanConfig,
    detect_language,
    scan_repository,
)
from repository_ingestion.types import (
    KNOWN_LANGUAGES,
    FileRecord,
    FolderRecord,
    RepositorySnapshot,
)

__all__ = [
    "DEFAULT_IGNORED_DIRS",
    "DEFAULT_IGNORED_FILES",
    "EXTENSION_LANGUAGE_MAP",
    "FileAnalysis",
    "FileRecord",
    "FolderRecord",
    "IngestionResult",
    "KNOWN_LANGUAGES",
    "RepositoryIngestionAgent",
    "RepositorySnapshot",
    "ScanConfig",
    "analyze_file",
    "detect_language",
    "ingest_repository",
    "scan_repository",
]
