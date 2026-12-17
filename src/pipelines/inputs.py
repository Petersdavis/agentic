"""Shared helpers for parsing structured pipeline inputs.

Layer-1 pipelines accept a human-readable prompt on stdin. Some pipelines
(``worker_agent``, ``review_agent``) also benefit from a structured payload
containing the task, workspace, container, and context. This module parses
the prompt as JSON when possible and degrades to a plain-text payload.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from pipelines.base import ensure_list, parse_json_response


def parse_structured_input(prompt: str) -> Dict[str, Any]:
    """Parse a pipeline prompt into a dict, tolerating plain text.

    Returns a dict with a ``prompt`` key holding the raw text plus any
    structured keys found in a JSON object embedded in the prompt.
    """
    raw = (prompt or "").strip()
    if not raw:
        return {"prompt": ""}
    try:
        parsed = parse_json_response(raw, dict)
    except ValueError:
        return {"prompt": raw}
    payload: Dict[str, Any] = {"prompt": raw}
    payload.update(parsed)
    return payload


def as_dict(value: Any) -> Dict[str, Any]:
    """Coerce a value to a dict, returning an empty dict for non-mappings."""
    return dict(value) if isinstance(value, dict) else {}


def as_list(value: Any) -> List[Any]:
    """Coerce a value to a list using the shared ``ensure_list`` helper."""
    return ensure_list(value)


def first_present(payload: Dict[str, Any], *keys: str) -> Optional[Any]:
    """Return the first non-empty value found under one of ``keys``."""
    for key in keys:
        value = payload.get(key)
        if value not in (None, "", [], {}):
            return value
    return None
