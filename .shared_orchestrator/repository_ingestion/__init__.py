"""Repository ingestion agent package.

Public API::

    from repository_ingestion import (
        RepositoryIngestionAgent, IngestionResult, ingest_repository,
        RepositorySnapshot, FileRecord, FolderRecord,
        ScanConfig, analyze_file,
        FileMemoryAgent, FileMemoryChunk, FileMemoryResult,
        create_file_memory_chunks,
    )

The agent walks a repository, records every file and folder, and captures each
file's full path, dependency handles (imports), exports and a short purpose
summary.  When a :class:`memory.MemorySubsystem` is supplied the snapshot is
also persisted into orchestrator memory.

:class:`FileMemoryAgent` is the LLM-backed counterpart: it parses each file's
contents with an LLM to author a memory chunk carrying the file's path,
dependencies, exports and summary.
"""

from __future__ import annotations

from repository_ingestion.agent import (
    IngestionResult,
    RepositoryIngestionAgent,
    ingest_repository,
)
from repository_ingestion.extractors import FileAnalysis, analyze_file
from repository_ingestion.file_memory_agent import (
    FileMemoryAgent,
    FileMemoryBatchResult,
    create_file_memory_chunks,
)
from repository_ingestion.file_memory_prompt import (
    build_file_memory_prompt,
    parse_file_memory_response,
    render_chunk_content,
)
from repository_ingestion.file_memory_types import FileMemoryChunk, FileMemoryResult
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
    "FileMemoryAgent",
    "FileMemoryBatchResult",
    "FileMemoryChunk",
    "FileMemoryResult",
    "FileRecord",
    "FolderRecord",
    "IngestionResult",
    "KNOWN_LANGUAGES",
    "RepositoryIngestionAgent",
    "RepositorySnapshot",
    "ScanConfig",
    "analyze_file",
    "build_file_memory_prompt",
    "create_file_memory_chunks",
    "detect_language",
    "ingest_repository",
    "parse_file_memory_response",
    "render_chunk_content",
    "scan_repository",
]
