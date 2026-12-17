"""Deterministic file payload rendering and fallback memory content.

Prompt instructions live in role files under ``src/roles`` (for files:
``file_summary.agents.md``). This module deterministically renders the user
payload for one file from its bytes and metadata, and renders deterministic
fallback content when no LLM reply is available.

LLM replies are stored verbatim as memory content; this module never parses
or coerces them. Only fields that map to SQLite columns (summary, tags,
metadata, provenance) are derived deterministically.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from repository_ingestion.types import FileMemoryChunk, FolderMemoryChunk

MAX_CONTENT_CHARS = 8_000

#: Extensions treated as data stores and previewed as their first N lines.
DATA_STORE_EXTENSIONS = frozenset({".csv", ".tsv", ".json", ".jsonl", ".ndjson"})
#: Number of leading lines shown for a data-store file.
DATA_STORE_PREVIEW_LINES = 50
#: Code files above this line count collapse indented blocks with ``<...>``.
INDENTED_ELISION_LINE_THRESHOLD = 500

_INDENTED_BLOCK_RE = re.compile(r"(?m)^(?:[ \t]+[^\n]*(?:\n|$))+")


def is_binary_bytes(raw: bytes) -> bool:
    """Return ``True`` when ``raw`` looks like a binary blob."""
    return b"\x00" in raw[:4096]


def is_data_store_path(path: str | Path) -> bool:
    """Return ``True`` when ``path`` has a data-store extension."""
    return Path(str(path)).suffix.lower() in DATA_STORE_EXTENSIONS


def elide_indented_blocks(content: str) -> str:
    """Replace contiguous blocks of indented lines with `` <...>``."""

    def _replace(match: re.Match[str]) -> str:
        matched = match.group(0)
        if not matched.strip():
            return matched
        return " <...>" + ("\n" if matched.endswith("\n") else "")

    return _INDENTED_BLOCK_RE.sub(_replace, content)


def build_file_memory_prompt(
    path: str,
    content: str,
    *,
    language: str = "text",
    dependencies: Optional[Sequence[str]] = None,
    api: Optional[Sequence[Dict[str, Any]]] = None,
    size_bytes: Optional[int] = None,
    is_binary: Optional[bool] = None,
    max_content_chars: int = MAX_CONTENT_CHARS,
) -> str:
    """Render the deterministic user payload sent to the ``file_summary`` role.

    Rules:

    1. Small non-binary file: full contents in a ``path: : size`` header block.
    2. Binary file: metadata only as ``<filepath>::<filesize>``.
    3. Data store (``.csv``, ``.json``, ...): first 50 lines with an explicit
       elision note in the header and an elision marker in the body.
    4. Code file above 500 lines: blocks of indented lines collapsed to
       `` <...>``.

    ``language``, ``dependencies``, and ``api`` remain accepted for backwards
    compatibility but are not rendered; the role derives them from the payload
    and the pipeline uses deterministic extractor hints only for fallbacks.
    """
    del language, dependencies, api  # hints are used only by fallback chunks
    raw = str(content or "")
    resolved_size = (
        int(size_bytes)
        if size_bytes is not None
        else len(raw.encode("utf-8", errors="replace"))
    )
    binary = bool(is_binary) if is_binary is not None else ("\x00" in raw[:4096])
    if binary:
        return f"{path}::{resolved_size}"

    lines = raw.splitlines()
    if is_data_store_path(path) and len(lines) > DATA_STORE_PREVIEW_LINES:
        omitted = len(lines) - DATA_STORE_PREVIEW_LINES
        preview = "\n".join(lines[:DATA_STORE_PREVIEW_LINES])
        header_label = (
            f"{path} (first {DATA_STORE_PREVIEW_LINES} of {len(lines)} lines; "
            f"{omitted} lines elided) :: {resolved_size}"
        )
        body = f"{preview}\n<... {omitted} lines elided ...>"
    elif len(lines) > INDENTED_ELISION_LINE_THRESHOLD:
        header_label = (
            f"{path} (indented blocks elided; {len(lines)} lines total) :: "
            f"{resolved_size}"
        )
        body = elide_indented_blocks(raw)
    else:
        header_label = f"{path} :: {resolved_size}"
        body = raw

    if max_content_chars and len(body) > max_content_chars:
        body = body[:max_content_chars].rstrip() + "\n<... truncated ...>"

    return "\n".join(
        [
            "path: : size",
            header_label,
            "",
            "contents:",
            body,
        ]
    )


def build_folder_memory_prompt(
    path: str,
    *,
    child_folders: Sequence[Dict[str, Any]] = (),
    child_files: Sequence[Dict[str, Any]] = (),
) -> str:
    """Render the prompt asking an LLM to summarize a folder from child memories."""
    label = path or "repository root"
    lines = [
        "Summarize this repository folder using ONLY the child memories below.",
        "",
        f"FOLDER PATH: {label}",
        "",
        "CHILD FOLDER MEMORIES:",
        json.dumps(list(child_folders), indent=2, default=str),
        "",
        "CHILD FILE MEMORIES:",
        json.dumps(list(child_files), indent=2, default=str),
        "",
        "Respond with ONLY a single JSON object with these keys:",
        '  "name": short human-readable folder name,',
        '  "description": one-paragraph description of the folder\'s purpose,',
        '  "tags": array of short lowercase topic tags.',
        "Do not wrap the JSON in prose. Do not invent facts.",
    ]
    return "\n".join(lines)


def render_fallback_file_content(chunk: FileMemoryChunk) -> str:
    """Render deterministic fallback content when no LLM reply is available."""
    dependencies = ", ".join(chunk.dependencies) if chunk.dependencies else "none"
    api_names = ", ".join(
        str(item.get("name") or "") for item in chunk.api if isinstance(item, dict)
    ) or "none"
    return "\n".join(
        [
            f"File: {chunk.path}",
            f"Language: {chunk.language}",
            f"Summary: {chunk.description or 'unknown'}",
            f"Dependencies: {dependencies}",
            f"API: {api_names}",
        ]
    )


def render_fallback_folder_content(chunk: FolderMemoryChunk) -> str:
    """Render deterministic fallback content when no LLM reply is available."""
    return "\n".join(
        [
            f"Folder: {chunk.path or '/'}",
            f"Summary: {chunk.description or 'unknown'}",
            f"Files: {chunk.file_count}",
        ]
    )
