"""Prompt construction and response parsing for LLM-authored file memories.

The file-memory agent asks an LLM to read a single file's contents and return a
structured JSON object describing the file.  This module owns both halves of
that contract:

* :func:`build_file_memory_prompt` renders the bounded prompt (file path,
  language, deterministic hints, and a truncated excerpt of the contents).
* :func:`parse_file_memory_response` turns the LLM's raw reply into a
  :class:`~repository_ingestion.file_memory_types.FileMemoryChunk`, tolerating
  fenced JSON, surrounding prose, and missing fields.

Keeping the prompt and the parser in one module means the JSON contract lives
in exactly one place.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Sequence

from repository_ingestion.file_memory_types import FileMemoryChunk


#: Maximum number of characters of file contents embedded in the prompt.
MAX_CONTENT_CHARS = 8000

#: Maximum number of dependency/export handles kept on a chunk.
MAX_HANDLES = 200

#: Maximum length of a chunk summary.
MAX_SUMMARY_CHARS = 240


def build_file_memory_prompt(
    path: str,
    content: str,
    *,
    language: str = "text",
    dependencies: Optional[Sequence[str]] = None,
    exports: Optional[Sequence[str]] = None,
    max_content_chars: int = MAX_CONTENT_CHARS,
) -> str:
    """Render the prompt asking an LLM to describe a single file.

    Args:
        path: Repository-relative POSIX path of the file.
        content: The file's text contents (truncated to ``max_content_chars``).
        language: Detected language identifier.
        dependencies: Deterministic dependency hints from the extractors.
        exports: Deterministic export hints from the extractors.
        max_content_chars: Cap on the number of content characters embedded.

    Returns:
        A prompt string instructing the model to reply with a single JSON object.
    """
    excerpt = str(content or "")
    truncated = False
    if max_content_chars and len(excerpt) > max_content_chars:
        excerpt = excerpt[:max_content_chars]
        truncated = True

    dep_hint = ", ".join(str(d) for d in (dependencies or [])[:MAX_HANDLES]) or "(none detected)"
    exp_hint = ", ".join(str(e) for e in (exports or [])[:MAX_HANDLES]) or "(none detected)"

    lines = [
        "You are a codebase cartographer. Read the file below and describe it as a",
        "single JSON object so it can be stored as a durable project memory.",
        "",
        f"FILE PATH: {path}",
        f"LANGUAGE: {language}",
        f"DETECTED DEPENDENCIES: {dep_hint}",
        f"DETECTED EXPORTS: {exp_hint}",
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
        '  "summary": one-line statement of the file\'s purpose (<= 200 chars),',
        '  "dependencies": array of import handles / dependency specifiers,',
        '  "exports": array of public symbols the file exposes,',
        '  "tags": array of short lowercase topic tags.',
        "Do not wrap the JSON in prose. Do not invent facts not present in the file.",
    ]
    return "\n".join(lines)


def parse_file_memory_response(
    raw_text: str,
    *,
    path: str,
    language: str = "text",
    fallback_dependencies: Optional[Sequence[str]] = None,
    fallback_exports: Optional[Sequence[str]] = None,
    fallback_summary: str = "",
) -> Optional[FileMemoryChunk]:
    """Parse an LLM reply into a :class:`FileMemoryChunk`.

    The parser is deliberately forgiving: it accepts fenced JSON, JSON embedded
    in prose, and missing/blank fields (falling back to the deterministic hints
    supplied by the caller).  It returns ``None`` only when no JSON object can
    be recovered at all.

    Args:
        raw_text: The raw text returned by the LLM.
        path: Repository-relative path the chunk describes.
        language: Detected language identifier.
        fallback_dependencies: Dependency hints used when the LLM omits them.
        fallback_exports: Export hints used when the LLM omits them.
        fallback_summary: Summary used when the LLM omits one.

    Returns:
        A populated :class:`FileMemoryChunk`, or ``None`` if unparseable.
    """
    obj = _extract_json_object(raw_text)
    if obj is None:
        return None

    summary = _one_line(str(obj.get("summary") or "")) or _one_line(fallback_summary)
    dependencies = _clean_handles(obj.get("dependencies"), fallback_dependencies or [])
    exports = _clean_handles(obj.get("exports"), fallback_exports or [])
    tags = _clean_handles(obj.get("tags"), [])

    chunk = FileMemoryChunk(
        path=path,
        summary=summary,
        dependencies=dependencies,
        exports=exports,
        language=language,
        tags=tags,
        source="llm",
    )
    chunk.content = render_chunk_content(chunk)
    return chunk


def render_chunk_content(chunk: FileMemoryChunk) -> str:
    """Render the memory content string for a :class:`FileMemoryChunk`.

    The rendered content always includes the file's path, dependencies, exports
    and summary so the persisted memory is self-describing.
    """
    lines = [
        f"File: {chunk.path}",
        f"Language: {chunk.language}",
        f"Summary: {chunk.summary or 'unknown'}",
        f"Dependencies: {', '.join(chunk.dependencies) if chunk.dependencies else 'none'}",
        f"Exports: {', '.join(chunk.exports) if chunk.exports else 'none'}",
    ]
    return "\n".join(lines)


_FENCED_JSON_RE = re.compile(
    r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE
)


def _extract_json_object(raw_text: str) -> Optional[Dict[str, Any]]:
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


def _clean_handles(values: Any, fallback: Sequence[str]) -> List[str]:
    """Normalize a list of dependency/export handles, falling back when empty."""
    raw: List[str] = []
    if isinstance(values, (list, tuple)):
        raw = [str(item) for item in values]
    elif isinstance(values, str):
        raw = [part for part in re.split(r"[,\n]", values)]

    seen: set[str] = set()
    cleaned: List[str] = []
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

    # Fall back to the deterministic hints, deduped and capped.
    fallback_seen: set[str] = set()
    result: List[str] = []
    for item in fallback:
        handle = str(item).strip()
        if not handle or handle in fallback_seen:
            continue
        fallback_seen.add(handle)
        result.append(handle)
        if len(result) >= MAX_HANDLES:
            break
    return result


def _one_line(text: str, limit: int = MAX_SUMMARY_CHARS) -> str:
    """Collapse whitespace in ``text`` and truncate to ``limit`` characters."""
    collapsed = " ".join(str(text or "").split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1].rstrip() + "…"
