"""Todo list management tools for agent task tracking."""

from __future__ import annotations

from typing import Any, Dict, List
from langchain_core.tools import tool


_STATUS_ICONS = {
    "pending": "[ ]",
    "in_progress": "[~]",
    "completed": "[x]",
    "done": "[x]",
}


@tool
def todo_write(todos: List[Dict[str, Any]]) -> str:
    """Create or update the structured task todo list to track multi-pass progress and ensure no requirements are forgotten.

    Args:
        todos: Complete list of todo items. Each item should be a dict containing:
            - id (str): Short identifier (e.g. "1", "stub-api", "unit-tests").
            - content (str): Description of the step or requirement to complete.
            - status (str): One of "pending", "in_progress", or "completed".
    """
    if not isinstance(todos, list) or not todos:
        return "Todo list is empty."

    lines = ["Current Todo List:"]
    completed_count = 0
    in_progress_count = 0
    pending_count = 0

    for idx, item in enumerate(todos, start=1):
        if not isinstance(item, dict):
            lines.append(f"  {idx}. [ ] {str(item)}")
            pending_count += 1
            continue

        item_id = str(item.get("id", idx))
        content = str(
            item.get("content")
            or item.get("task")
            or item.get("description")
            or item.get("title")
            or ""
        ).strip()
        raw_status = str(item.get("status", "pending")).lower().strip()
        icon = _STATUS_ICONS.get(raw_status, "[ ]")

        if raw_status in ("completed", "done"):
            completed_count += 1
        elif raw_status == "in_progress":
            in_progress_count += 1
        else:
            pending_count += 1

        lines.append(f"  {item_id}. {icon} ({raw_status}) {content}")

    lines.append(
        f"Summary: {completed_count} completed, {in_progress_count} in_progress, {pending_count} pending (total {len(todos)})."
    )
    return "\n".join(lines)
