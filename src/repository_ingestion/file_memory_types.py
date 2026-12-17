"""Backwards-compatible aliases for repository ingestion memory types.

The canonical dataclasses now live in :mod:`repository_ingestion.types`.
This module re-exports them so existing imports of
``repository_ingestion.file_memory_types`` (notably ``FileMemoryChunk``)
continue to work without duplicating definitions.
"""

from __future__ import annotations

from repository_ingestion.types import FileMemoryChunk, FolderMemoryChunk

__all__ = ["FileMemoryChunk", "FolderMemoryChunk"]
