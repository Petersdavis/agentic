"""Data model for repository ingestion snapshots and memory chunks.

Every record is a plain dataclass with ``to_dict()`` / ``from_dict()``
helpers so snapshots and chunks can be serialized to JSON, persisted to
SQLite, or embedded without a custom encoder.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class FileMemoryChunk:
    """A semantic memory chunk describing a single repository file."""

    path: str
    """Repository-relative POSIX path."""

    name: str = ""
    """Basename of the file (or path fallback)."""

    dependencies: List[str] = field(default_factory=list)
    """Import handles / dependency specifiers referenced by the file."""

    api: List[Dict[str, Any]] = field(default_factory=list)
    """Deterministic API hints extracted from the file.

    Each entry has ``name``, ``kind``, and ``description`` keys.
    """

    description: str = ""
    """Deterministic one-line summary mapped to the SQLite ``summary`` column."""

    language: str = "text"
    tags: List[str] = field(default_factory=list)
    content: str = ""
    """Verbatim summarizer reply, or deterministic fallback content."""

    metadata: Dict[str, Any] = field(default_factory=dict)
    source: str = "llm"

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "FileMemoryChunk":
        known = {item.name for item in dataclasses.fields(cls)}
        return cls(**{key: value for key, value in data.items() if key in known})


@dataclass
class FolderMemoryChunk:
    """A semantic memory chunk describing a single repository folder."""

    path: str
    """Repository-relative POSIX path (``""`` for the repository root)."""

    name: str = ""
    description: str = ""

    files: List[str] = field(default_factory=list)
    folders: List[str] = field(default_factory=list)
    file_count: int = 0

    content: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)
    source: str = "llm"

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "FolderMemoryChunk":
        known = {item.name for item in dataclasses.fields(cls)}
        return cls(**{key: value for key, value in data.items() if key in known})


@dataclass
class FileRecord:
    """Deterministic scan/analysis record for a file."""

    path: str
    name: str = ""
    folder: str = ""
    language: str = "text"
    size_bytes: int = 0
    line_count: int = 0
    dependencies: List[str] = field(default_factory=list)
    api: List[Dict[str, Any]] = field(default_factory=list)
    summary: str = ""
    is_binary: bool = False
    too_large: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)


@dataclass
class RepositorySnapshot:
    """The complete in-memory picture of a scanned repository."""

    root: str
    files: List[FileRecord] = field(default_factory=list)
    folders: List[str] = field(default_factory=list)
    skipped: List[str] = field(default_factory=list)
    ingested_at: str = ""

    def stats(self) -> Dict[str, Any]:
        languages: Dict[str, int] = {}
        for record in self.files:
            languages[record.language] = languages.get(record.language, 0) + 1
        return {
            "root": self.root,
            "file_count": len(self.files),
            "folder_count": len(self.folders),
            "skipped_count": len(self.skipped),
            "total_bytes": sum(record.size_bytes for record in self.files),
            "languages": dict(sorted(languages.items())),
            "ingested_at": self.ingested_at,
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "root": self.root,
            "ingested_at": self.ingested_at,
            "files": [record.to_dict() for record in self.files],
            "folders": list(self.folders),
            "skipped": list(self.skipped),
        }


def normalize_path(path: str) -> str:
    """Normalize a repository-relative path to POSIX form without leading ``./``."""
    cleaned = str(path or "").replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.strip("/")


def parent_folder(path: str) -> str:
    """Return the repository-relative parent folder (``""`` for root)."""
    normalized = normalize_path(path)
    if "/" not in normalized:
        return ""
    return normalized.rsplit("/", 1)[0]


def folder_depth(path: str) -> int:
    """Return the nesting depth of a folder path (root is 0)."""
    normalized = normalize_path(path)
    if not normalized:
        return 0
    return normalized.count("/") + 1


def list_folder_head(
    paths: List[str], limit: int = 10
) -> List[str]:
    """Return the first ``limit`` paths from a deterministic sorted list."""
    return sorted(paths)[:limit]
