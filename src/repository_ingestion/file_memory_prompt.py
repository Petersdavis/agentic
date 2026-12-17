"""Prompt construction and response parsing for repository memories.

This module is the single place that defines the JSON contract exchanged
with the summarizing LLM for both file memories and folder memories.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Sequence

from repository_ingestion.types import FileMemoryChunk, FolderMemoryChunk

MAX_CONTENT_CHARS = 8_000
MAX_HANDLES = 200
MAX_SUMMARY_CHARS = 240


def build_file_memory_prompt(
    path: str,
    content: str,
    *,
    language: str = "text",
    dependencies: Optional[Sequence[str]] = None,
    api: Optional[Sequence[Dict[str, Any]]] = None,
    max_content_chars: int = MAX_CONTENT_CHARS,
) -> str:
    """Render the prompt asking an LLM to describe a single file."""
    excerpt = str(content or "")
    truncated = False
    if max_content_chars and len(excerpt) > max_content_chars:
        excerpt = excerpt[:max_content_chars]
        truncated = True

    dependency_hint = (
        ", ".join(str(item) for item in (dependencies or [])[:MAX_HANDLES])
        or "(none detected)"
    )
    api_hint = (
        ", ".join(
            str(item.get("name"))
            for item in (api or [])[:MAX_HANDLES]
            if isinstance(item, dict)
        )
        or "(none detected)"
    )

    lines = [
        "You are a codebase cartographer. Read the file below and describe it as a",
        "single JSON object so it can be stored as a durable project memory.",
        "",
        f"FILE PATH: {path}",
        f"LANGUAGE: {language}",
        f"DETECTED DEPENDENCIES: {dependency_hint}",
        f"DETECTED API: {api_hint}",
        "",
        "FILE CONTENTS:",
        "```",
        excerpt,
        "```",
    ]
    if truncated:
        lines.append(
            f"(Contents truncated to the first {max_content_chars} characters.)"
        )
    lines += [
        "",
        "Respond with ONLY a single JSON object with these keys:",
        '  "name": short human-readable name for the file,',
        '  "description": one-line purpose statement (<= 200 chars),',
        '  "dependencies": array of import handles / dependency specifiers,',
        '  "api": array of objects {"name", "kind", "description"},',
        '  "tags": array of short lowercase topic tags.',
        "Do not wrap the JSON in prose. Do not invent facts not present in the file.",
    ]
    return "\n".join(lines)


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


def render_chunk_content(chunk: FileMemoryChunk) -> str:
    """Render the persisted memory content for a :class:`FileMemoryChunk`."""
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


def render_folder_content(chunk: FolderMemoryChunk) -> str:
    """Render the persisted memory content for a :class:`FolderMemoryChunk`."""
    return "\n".join(
        [
            f"Folder: {chunk.path or '/'}",
            f"Summary: {chunk.description or 'unknown'}",
            f"Files: {chunk.file_count}",
        ]
    )


def parse_file_memory_response(
    raw_text: str,
    *,
    path: str,
    language: str = "text",
    fallback_dependencies: Optional[Sequence[str]] = None,
    fallback_api: Optional[Sequence[Dict[str, Any]]] = None,
    fallback_summary: str = "",
) -> Optional[FileMemoryChunk]:
    """Parse an LLM reply into a :class:`FileMemoryChunk`, or ``None``."""
    payload = extract_json_object(raw_text)
    if payload is None:
        return None

    description = one_line(
        str(payload.get("description") or payload.get("summary") or "")
    ) or one_line(fallback_summary)
    dependencies = clean_handles(
        payload.get("dependencies"), fallback_dependencies or []
    )
    api = clean_api(payload.get("api"), fallback_api or [])
    tags = clean_handles(payload.get("tags"), [])
    name = str(payload.get("name") or "").strip() or path.rsplit("/", 1)[-1]

    chunk = FileMemoryChunk(
        path=path,
        name=name,
        description=description,
        dependencies=dependencies,
        api=api,
        language=language,
        tags=tags,
        source="llm",
    )
    chunk.content = render_chunk_content(chunk)
    return chunk


def parse_folder_memory_response(
    raw_text: str,
    *,
    path: str,
    files: Sequence[str] = (),
    folders: Sequence[str] = (),
    file_count: int = 0,
    fallback_summary: str = "",
) -> Optional[FolderMemoryChunk]:
    """Parse an LLM reply into a :class:`FolderMemoryChunk`, or ``None``."""
    payload = extract_json_object(raw_text)
    if payload is None:
        return None

    description = one_line(
        str(payload.get("description") or payload.get("summary") or ""),
        limit=MAX_SUMMARY_CHARS * 4,
    ) or one_line(fallback_summary)
    name = (
        str(payload.get("name") or "").strip()
        or (path.rsplit("/", 1)[-1] if path else "repository root")
    )
    chunk = FolderMemoryChunk(
        path=path,
        name=name,
        description=description,
        files=list(files),
        folders=list(folders),
        file_count=file_count,
        source="llm",
        metadata={"tags": clean_handles(payload.get("tags"), [])},
    )
    chunk.content = render_folder_content(chunk)
    return chunk


def extract_json_object(raw_text: str) -> Optional[Dict[str, Any]]:
    """Extract the first JSON object from ``raw_text`` (fenced or bare)."""
    if not raw_text or not str(raw_text).strip():
        return None
    text = str(raw_text).strip()
    fenced = _FENCED_JSON_RE.search(text)
    candidate = fenced.group(1) if fenced else text
    if not fenced:
        brace = re.search(r"\{.*\}", candidate, re.DOTALL)
        if brace:
            candidate = brace.group(0)
    try:
        parsed = json.loads(candidate)
    except (ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def clean_handles(values: Any, fallback: Sequence[str]) -> List[str]:
    """Normalize a list of string handles, falling back when empty."""
    raw: List[str] = []
    if isinstance(values, (list, tuple)):
        raw = [str(item) for item in values]
    elif isinstance(values, str):
        raw = [part for part in re.split(r"[,\n]", values)]

    cleaned: List[str] = []
    seen: set[str] = set()
    for item in raw:
        handle = str(item).strip()
        if not handle or handle in seen:
            continue
        seen.add(handle)
        cleaned.append(handle)
        if len(cleaned) >= MAX_HANDLES:
            break
    if cleaned:
        return cleaned

    result: List[str] = []
    fallback_seen: set[str] = set()
    for item in fallback:
        handle = str(item).strip()
        if not handle or handle in fallback_seen:
            continue
        fallback_seen.add(handle)
        result.append(handle)
        if len(result) >= MAX_HANDLES:
            break
    return result


def clean_api(
    values: Any, fallback: Sequence[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """Normalize API entries into ``{"name", "kind", "description"}`` objects."""
    raw: List[Dict[str, Any]] = []
    if isinstance(values, (list, tuple)):
        for item in values:
            if isinstance(item, dict) and str(item.get("name") or "").strip():
                raw.append(
                    {
                        "name": str(item.get("name")).strip(),
                        "kind": str(item.get("kind") or "symbol").strip(),
                        "description": one_line(str(item.get("description") or "")),
                    }
                )
            elif isinstance(item, str) and item.strip():
                raw.append(
                    {
                        "name": item.strip(),
                        "kind": "symbol",
                        "description": "",
                    }
                )
    if raw:
        return raw
    return [dict(item) for item in fallback if isinstance(item, dict)]


def one_line(text: str, limit: int = MAX_SUMMARY_CHARS) -> str:
    """Collapse whitespace in ``text`` and truncate to ``limit`` characters."""
    collapsed = " ".join(str(text or "").split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1].rstrip() + "…"


_FENCED_JSON_RE = re.compile(
    r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE
)
