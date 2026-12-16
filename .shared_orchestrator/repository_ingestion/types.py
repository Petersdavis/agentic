"""Data model for repository ingestion snapshots.

The ingestion agent walks a repository and produces a :class:`RepositorySnapshot`
containing one :class:`FileRecord` per file and one :class:`FolderRecord` per
directory.  Every record captures the file's full path, its dependency handles
(imports), its exports, and a short summary of its purpose.

All records are plain dataclasses with ``to_dict()`` helpers so a snapshot can be
serialized to JSON, persisted to SQLite, or embedded into the memory store
without any custom encoder.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


#: Languages the ingestion agent knows how to analyse.
KNOWN_LANGUAGES = frozenset(
    {
        "python",
        "javascript",
        "typescript",
        "rust",
        "go",
        "java",
        "c",
        "cpp",
        "csharp",
        "ruby",
        "php",
        "shell",
        "sql",
        "yaml",
        "json",
        "toml",
        "markdown",
        "text",
    }
)


@dataclass
class FileRecord:
    """A single ingested file: path, dependencies, exports and purpose summary."""

    path: str
    """Repository-relative POSIX path, e.g. ``.shared_orchestrator/memory.py``."""

    name: str = ""
    """Basename of the file."""

    folder: str = ""
    """Repository-relative POSIX path of the containing folder (``""`` for root)."""

    language: str = "text"
    """Detected language identifier (see :data:`KNOWN_LANGUAGES`)."""

    size_bytes: int = 0
    line_count: int = 0

    dependencies: List[str] = field(default_factory=list)
    """Import handles / dependency specifiers referenced by the file."""

    exports: List[str] = field(default_factory=list)
    """Public symbols the file exposes (functions, classes, constants, ...)."""

    summary: str = ""
    """One-line summary of the file's purpose."""

    docstring: str = ""
    """Leading module docstring / header comment, when present."""

    symbols: List[str] = field(default_factory=list)
    """Top-level symbols defined in the file (functions, classes, ...)."""

    is_binary: bool = False
    truncated: bool = False
    """True when the file was too large to analyse and only metadata was kept."""

    def to_dict(self) -> Dict[str, Any]:
        """Return a JSON-serializable mapping for this file record."""
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "FileRecord":
        """Rebuild a :class:`FileRecord` from :meth:`to_dict` output."""
        known = {f.name for f in dataclasses.fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass
class FolderRecord:
    """A single ingested directory and the files/folders it directly contains."""

    path: str
    """Repository-relative POSIX path (``""`` for the repository root)."""

    name: str = ""
    files: List[str] = field(default_factory=list)
    """Repository-relative paths of files directly inside this folder."""

    folders: List[str] = field(default_factory=list)
    """Repository-relative paths of child folders."""

    file_count: int = 0
    """Total number of files in this folder's subtree."""

    summary: str = ""
    """One-line summary of the folder's purpose."""

    def to_dict(self) -> Dict[str, Any]:
        """Return a JSON-serializable mapping for this folder record."""
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "FolderRecord":
        """Rebuild a :class:`FolderRecord` from :meth:`to_dict` output."""
        known = {f.name for f in dataclasses.fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass
class RepositorySnapshot:
    """The complete in-memory picture of an ingested repository."""

    root: str
    """Absolute path of the ingested repository root."""

    files: List[FileRecord] = field(default_factory=list)
    folders: List[FolderRecord] = field(default_factory=list)

    skipped: List[str] = field(default_factory=list)
    """Repository-relative paths skipped by ignore rules or size limits."""

    ingested_at: str = ""
    """UTC ISO-8601 timestamp of when the snapshot was produced."""

    def file_map(self) -> Dict[str, FileRecord]:
        """Return ``{path: FileRecord}`` for O(1) lookups."""
        return {record.path: record for record in self.files}

    def folder_map(self) -> Dict[str, FolderRecord]:
        """Return ``{path: FolderRecord}`` for O(1) lookups."""
        return {record.path: record for record in self.folders}

    def file(self, path: str) -> Optional[FileRecord]:
        """Return the record for ``path`` (normalized to POSIX) or ``None``."""
        return self.file_map().get(_normalize_path(path))

    def folder(self, path: str) -> Optional[FolderRecord]:
        """Return the folder record for ``path`` (normalized to POSIX) or ``None``."""
        return self.folder_map().get(_normalize_path(path))

    def dependency_graph(self) -> Dict[str, List[str]]:
        """Return ``{file path: [dependency handles]}`` for every ingested file."""
        return {record.path: list(record.dependencies) for record in self.files}

    def stats(self) -> Dict[str, Any]:
        """Return aggregate counts describing the snapshot."""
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
        """Return a JSON-serializable mapping for the whole snapshot."""
        return {
            "root": self.root,
            "ingested_at": self.ingested_at,
            "files": [record.to_dict() for record in self.files],
            "folders": [record.to_dict() for record in self.folders],
            "skipped": list(self.skipped),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "RepositorySnapshot":
        """Rebuild a :class:`RepositorySnapshot` from :meth:`to_dict` output."""
        return cls(
            root=str(data.get("root") or ""),
            files=[FileRecord.from_dict(item) for item in data.get("files") or []],
            folders=[FolderRecord.from_dict(item) for item in data.get("folders") or []],
            skipped=[str(item) for item in data.get("skipped") or []],
            ingested_at=str(data.get("ingested_at") or ""),
        )


def _normalize_path(path: str) -> str:
    """Normalize a repository-relative path to POSIX form without a leading ``./``."""
    cleaned = str(path or "").replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.strip("/")
