"""Memory-oriented support functions wrapped by the ``memory_manager`` role.

All functions accept an injected :class:`storage.memory_store.MemoryStore` so
callers (tools, pipelines, tests) control the dependency graph rather than
relying on module-level globals.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from storage.memory_store import MemoryStore
from storage.schema import MEMORY_TYPES
from tools.contract import tool_error, tool_ok


def create_memory(
    store: MemoryStore,
    content: str,
    *,
    project: str = "default",
    memory_type: str = "general",
    scope: str = "project",
    category: str = "discovery",
    summary: str = "",
    tags: Optional[Sequence[str]] = None,
    metadata: Optional[Dict[str, Any]] = None,
    embedding: Optional[Sequence[float]] = None,
    provenance: Optional[Dict[str, Any]] = None,
    reason: str = "Initial memory creation",
    actor: str = "memory_agent",
) -> Dict[str, Any]:
    """Create a memory and return a layer-2 contract payload."""
    try:
        record = store.create_memory(
            content,
            project=project,
            memory_type=memory_type,
            scope=scope,
            category=category,
            summary=summary,
            tags=tags,
            metadata=metadata,
            embedding=embedding,
            provenance=provenance,
            reason=reason,
            actor=actor,
        )
    except Exception as exc:  # noqa: BLE001 - report through output contract
        return tool_error(str(exc))
    return tool_ok(
        f"Created {memory_type} memory {record['id']} for project '{project}'.",
        {"memory": record},
    )


def update_memory(
    store: MemoryStore,
    memory_id: str,
    **fields: Any,
) -> Dict[str, Any]:
    """Update a memory and return a layer-2 contract payload."""
    try:
        record = store.update_memory(memory_id, **fields)
    except Exception as exc:  # noqa: BLE001 - report through output contract
        return tool_error(str(exc))
    return tool_ok(
        f"Updated memory {memory_id} to version {record['version']}.",
        {"memory": record},
    )


def query_memory(
    store: MemoryStore,
    *,
    project: Optional[str] = None,
    memory_type: Optional[str] = None,
    memory_types: Optional[Sequence[str]] = None,
    category: Optional[str] = None,
    search: Optional[str] = None,
    include_stale: bool = False,
    limit: int = 50,
) -> Dict[str, Any]:
    """List or search memories, preferring non-stale records unless asked."""
    try:
        records = store.list_memories(
            project=project,
            memory_type=memory_type,
            memory_types=memory_types,
            category=category,
            search=search,
            include_stale=include_stale,
            limit=limit,
        )
    except Exception as exc:  # noqa: BLE001 - report through output contract
        return tool_error(str(exc))
    label = memory_type or "memories"
    return tool_ok(f"Found {len(records)} {label} record(s).", records)


def delete_memories_by_type(
    store: MemoryStore,
    *,
    project: Optional[str] = None,
    memory_types: Sequence[str] = ("file", "folder"),
) -> Dict[str, Any]:
    """Delete all memories of the given types and return a contract payload."""
    invalid = [kind for kind in memory_types if kind not in MEMORY_TYPES]
    if invalid:
        return tool_error(f"Invalid memory type(s): {', '.join(invalid)}.")
    try:
        removed = store.delete_by_type(project=project, memory_types=memory_types)
    except Exception as exc:  # noqa: BLE001 - report through output contract
        return tool_error(str(exc))
    joined = ", ".join(memory_types)
    return tool_ok(
        f"Deleted {removed} {joined} memory record(s).",
        {"deleted": removed, "types": list(memory_types)},
    )


def inspect_provenance(
    store: MemoryStore,
    memory_id: str,
    *,
    include_lineage: bool = True,
) -> Dict[str, Any]:
    """Return provenance (and optionally lineage) for a memory."""
    try:
        provenance = store.get_provenance(memory_id)
        lineage = store.get_lineage(memory_id) if include_lineage else []
    except Exception as exc:  # noqa: BLE001 - report through output contract
        return tool_error(str(exc))
    return tool_ok(
        f"Memory {memory_id} has {len(provenance)} provenance and "
        f"{len(lineage)} lineage record(s).",
        {"provenance": provenance, "lineage": lineage},
    )


def memory_summary_by_type(
    store: MemoryStore,
    *,
    project: Optional[str] = None,
    include_stale: bool = False,
) -> Dict[str, Any]:
    """Summarize memory counts grouped by memory type for a project."""
    try:
        records = store.list_memories(
            project=project, include_stale=include_stale, limit=10_000
        )
    except Exception as exc:  # noqa: BLE001 - report through output contract
        return tool_error(str(exc))
    counts: Dict[str, int] = {}
    for record in records:
        memory_type = record.get("memory_type") or "general"
        counts[memory_type] = counts.get(memory_type, 0) + 1
    counts = dict(sorted(counts.items()))
    rendered = ", ".join(f"{key}={value}" for key, value in counts.items()) or "none"
    return tool_ok(
        f"Memory counts by type: {rendered}.",
        {"counts": counts, "total": len(records)},
    )
