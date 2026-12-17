"""Repository ingestion package.

Public API::

    from repository_ingestion import (
        RepositoryIngestionAgent, IngestionResult, ingest_repository,
        RepositorySnapshot, FileRecord,
        ScanConfig, analyze_file,
        FileMemoryAgent, FileMemoryChunk, FileMemoryBatchResult,
        FolderMemoryChunk, create_file_memory_chunks,
    )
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
    DATA_STORE_EXTENSIONS,
    DATA_STORE_PREVIEW_LINES,
    INDENTED_ELISION_LINE_THRESHOLD,
    build_file_memory_prompt,
    build_folder_memory_prompt,
    elide_indented_blocks,
    is_binary_bytes,
    is_data_store_path,
    render_fallback_file_content,
    render_fallback_folder_content,
)
from repository_ingestion.scanner import (
    DEFAULT_IGNORED_DIRS,
    DEFAULT_IGNORED_FILES,
    EXTENSION_LANGUAGE_MAP,
    GitIgnoreMatcher,
    ScanConfig,
    detect_language,
    scan_repository,
)
from repository_ingestion.types import (
    FileMemoryChunk,
    FileRecord,
    FolderMemoryChunk,
    RepositorySnapshot,
    parent_folder,
)

__all__ = [
    "DATA_STORE_EXTENSIONS",
    "DATA_STORE_PREVIEW_LINES",
    "DEFAULT_IGNORED_DIRS",
    "DEFAULT_IGNORED_FILES",
    "EXTENSION_LANGUAGE_MAP",
    "INDENTED_ELISION_LINE_THRESHOLD",
    "FileAnalysis",
    "FileMemoryAgent",
    "FileMemoryBatchResult",
    "FileMemoryChunk",
    "FileRecord",
    "FolderMemoryChunk",
    "GitIgnoreMatcher",
    "IngestionResult",
    "RepositoryIngestionAgent",
    "RepositorySnapshot",
    "ScanConfig",
    "analyze_file",
    "build_file_memory_prompt",
    "build_folder_memory_prompt",
    "create_file_memory_chunks",
    "detect_language",
    "elide_indented_blocks",
    "ingest_repository",
    "is_binary_bytes",
    "is_data_store_path",
    "parent_folder",
    "render_fallback_file_content",
    "render_fallback_folder_content",
    "scan_repository",
]
