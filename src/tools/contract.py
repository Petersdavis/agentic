"""Shared MCP layer 2 output-contract helpers.

Layer 2 agents expose a terse human-readable contract::

    {
      "ok": bool,
      "error": optional str,
      "summary": str,        # limited to 350 characters
      "results": optional body
    }

Centralising the helpers here keeps ``memory_tools`` and ``task_tools``
consistent and avoids duplicating summary truncation logic.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

SUMMARY_CHAR_LIMIT = 350


def truncate_summary(text: str, limit: int = SUMMARY_CHAR_LIMIT) -> str:
    """Collapse whitespace and truncate ``text`` to the contract summary limit."""
    collapsed = " ".join(str(text or "").split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 3].rstrip() + "..."


def tool_ok(summary: str, results: Any = None) -> Dict[str, Any]:
    """Build a successful layer-2 payload."""
    payload: Dict[str, Any] = {"ok": True, "summary": truncate_summary(summary)}
    if results is not None:
        payload["results"] = results
    return payload


def tool_error(error: str, summary: Optional[str] = None) -> Dict[str, Any]:
    """Build a failed layer-2 payload."""
    message = truncate_summary(summary or error)
    return {"ok": False, "error": str(error), "summary": message}
