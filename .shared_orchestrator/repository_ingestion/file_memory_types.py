"""Data model for LLM-authored file memory chunks.

A *file memory chunk* is the durable, retrievable memory record produced for a
single repository file.  Unlike the deterministic :class:`FileRecord` produced
by the scanner/extractors, a chunk is authored by an LLM agent that reads the
file's contents and returns a structured summary.

Every chunk is guaranteed to carry the four facts the task requires:

* ``path``          — the file's repository-relative POSIX path
* ``dependencies``  — import handles / dependency specifiers
* ``exports``       — public symbols the file exposes
* ``summary``       — a one-line statement of the file's purpose

The dataclasses here are plain and JSON-serializable via ``to_dict()`` so a
chunk can be persisted to SQLite, embedded into the memory store, or shipped
over the wire without a custom encoder.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class FileMemoryChunk:
    """An LLM-authored memory chunk describing a single repository file."""

    path: str
    """Repository-relative POSIX path, e.g. ``.shared_orchestrator/memory.py``."""

    summary: str = ""
    """One-line statement of the file's purpose (LLM-authored)."""

    dependencies: List[str] = field(default_factory=list)
    """Import handles / dependency specifiers referenced by the file."""

    exports: List[str] = field(default_factory=list)
    """Public symbols the file exposes (functions, classes, constants, ...)."""

    language: str = "text"
    """Detected language identifier for the file."""

    content: str = ""
    """The rendered memory content string persisted to the memory store."""

    tags: List[str] = field(default_factory=list)
    """Tags attached to the memory record."""

    metadata: Dict[str, Any] = field(default_factory=dict)
    """Extra structured metadata stored alongside the memory."""

    source: str = "llm"
    """How the chunk was produced: ``"llm"`` or ``"fallback"``."""

    def to_dict(self) -> Dict[str, Any]:
        """Return a JSON-serializable mapping for this chunk."""
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "FileMemoryChunk":
        """Rebuild a :class:`FileMemoryChunk` from :meth:`to_dict` output."""
        known = {f.name for f in dataclasses.fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass
class FileMemoryResult:
    """Outcome of creating a memory chunk for a single file."""

    chunk: FileMemoryChunk
    memory_id: Optional[str] = None
    """Memory id when the chunk was persisted, else ``None``."""

    persisted: bool = False
    """True when the chunk was written to the memory store."""

    error: str = ""
    """Non-empty when the LLM call failed and a fallback chunk was produced."""

    def to_dict(self) -> Dict[str, Any]:
        """Return a JSON-serializable mapping of the result."""
        return {
            "chunk": self.chunk.to_dict(),
            "memory_id": self.memory_id,
            "persisted": self.persisted,
            "error": self.error,
        }
