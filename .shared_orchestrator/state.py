"""State definition for LangGraph orchestrator."""

from __future__ import annotations

from typing import Any, Dict, List, TypedDict


class AgentState(TypedDict, total=False):
    """Execution state schema passed across nodes in the StateGraph."""
    tasks: List[dict]
    target_task_ids: List[str]
    current_task_id: str
    current_task: dict
    workspace_path: str
    workspace_branch: str
    base_branch: str
    review_status: str  # "APPROVED" | "REJECTED" | "BLOCKED" | "PENDING" | "COMPLETED"
    attempt_count: int
    feedback: str
    diff: str
    validation_output: str
    grooming_summary: Dict[str, Any]
    grooming_report: str
    proposed_plan: Dict[str, Any]
    groomer_feedback: str
    groomer_approved: bool
    db_path: str
    retrieved_memories: List[Dict[str, Any]]
    memory_context: str
    memory_curation: str
    memory_summary: str
    merge_commit_sha: str
    merged_diff: str
    merged_files: List[str]
    suggested_skills: List[str]
    logs: List[str]
    messages: List[Any]
    # Observability correlation identifiers
    thread_id: str
    span_id: str
    conversation_id: str
