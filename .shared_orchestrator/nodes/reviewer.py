"""Reviewer node execution logic."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, Optional

from config import config
from models import get_model_for_role, load_role_prompt
from workspace import EphemeralWorkspace, WorkspaceManager

try:
    from feedback_parser import parse_test_diagnostics
except ImportError:
    from ..feedback_parser import parse_test_diagnostics

try:
    from circuit_breaker import write_circuit_breaker_issue
    from plan_manager import read_task_spec, update_task_scratch_notes, update_task_status
    from state import AgentState
except ImportError:
    from ..circuit_breaker import write_circuit_breaker_issue
    from ..plan_manager import read_task_spec, update_task_scratch_notes, update_task_status
    from ..state import AgentState


def reviewer_node_exec(
    state: AgentState,
    repo_root: Path,
    plan_id: str,
    workspace_manager: WorkspaceManager,
    validation_runner: Optional[Any] = None,
    telemetry: Optional[Any] = None,
    store: Optional[Any] = None,
    prompt: Optional[str] = None,
    system_prompt: Optional[str] = None,
) -> Dict[str, Any]:
    """Inspects diff, verifies acceptance criteria, and enforces 3-attempt circuit breaker.

    ``prompt`` / ``system_prompt`` let the generic ``review`` verb drive this
    node with a prompt rendered from the node's ``context:`` bundle.  When they
    are omitted the legacy inline evaluation prompt is used.
    """
    task_id = state.get("current_task_id", "")
    attempts = state.get("attempt_count", 1)
    task_spec = state.get("current_task") or read_task_spec(task_id, plan_id, store=store)
    ws_path = Path(state["workspace_path"])
    ws = EphemeralWorkspace(
        task_id=task_id,
        repo_root=repo_root,
        worktree_path=ws_path,
        branch_name=state.get("workspace_branch", f"task/{task_id}"),
        base_branch=state.get("base_branch", "main"),
    )

    logs = state.get("logs", []) + [
        f"[Reviewer] Evaluating changes for {task_id} (Attempt {attempts})."
    ]

    if telemetry:
        telemetry.log_orchestrator(
            f"Reviewer evaluating '{task_id}' (Attempt {attempts})."
        )

    # Evaluate validation outcome and git diff
    val_output = state.get("validation_output", "")
    current_diff = state.get("diff", "")
    parsed_feedback = parse_test_diagnostics(val_output)

    review_passed = True
    feedback = ""

    # Gate 1: Check zero diff (worker produced nothing)
    if not validation_runner and not current_diff:
        review_passed = False
        feedback = "REJECTED: No git diff or code modifications were produced in the workspace."

    # Gate 2: Check test execution diagnostics
    elif parsed_feedback.is_failure:
        review_passed = False
        feedback = parsed_feedback.format_feedback()

    # Gate 3: Evaluate diff against acceptance criteria with Reviewer LLM
    elif not validation_runner:
        reviewer_valid = config.validate_keys(["reviewer"]).get("reviewer", False)
        if reviewer_valid:
            try:
                effective_system_prompt = system_prompt or load_role_prompt("reviewer")
                model = get_model_for_role("reviewer")
                if prompt:
                    eval_prompt = prompt
                else:
                    reqs_text = "\n".join(f"- {r}" for r in task_spec.get("requirements", []))
                    eval_prompt = (
                        f"Task ID: {task_id}\n"
                        f"Title: {task_spec.get('title')}\n"
                        f"Requirements:\n{reqs_text}\n"
                        f"Target Context Globs: {task_spec.get('context', [])}\n\n"
                        f"Worker Validation & Output:\n{val_output}\n\n"
                        f"Git Diff Produced:\n{current_diff}\n\n"
                        "Please evaluate the diff against the task requirements according to your role instructions.\n"
                        "Respond in the exact format:\n"
                        "- **STATUS:** [APPROVED | REJECTED]\n"
                        "- **SUMMARY:** Brief evaluation of the diff.\n"
                        "- **FEEDBACK:** (If REJECTED) Actionable list of specific fixes required before re-attempting."
                    )
                try:
                    from telemetry import (
                        record_token_usage as _record_usage,
                        resolve_model_name as _resolve_model_name,
                        start_span as _start_span,
                    )
                except Exception:  # noqa: BLE001
                    _start_span = None  # type: ignore[assignment]
                    _record_usage = None  # type: ignore[assignment]
                    _resolve_model_name = None  # type: ignore[assignment]

                _reviewer_model = _resolve_model_name("reviewer", model) if _resolve_model_name else None
                if _start_span is not None:
                    with _start_span(
                        "llm.request",
                        kind="client",
                        attributes={
                            "llm.role": "reviewer",
                            "llm.model": _reviewer_model,
                            "agent.thread_id": state.get("thread_id"),
                            "agent.conversation_id": state.get("conversation_id"),
                        },
                    ) as _span:
                        resp = model.invoke([("system", effective_system_prompt), ("human", eval_prompt)])
                        if _record_usage is not None:
                            _record_usage(_span, resp, model=_reviewer_model)
                else:
                    resp = model.invoke([("system", effective_system_prompt), ("human", eval_prompt)])
                resp_text = str(resp.content) if hasattr(resp, "content") else str(resp)
                logs.append(f"[Reviewer LLM] Evaluation:\n{resp_text}")
                try:
                    from telemetry import log_agent_event as _log_agent_event

                    _log_agent_event(
                        agent="reviewer",
                        stream="orchestrator",
                        thread_id=state.get("thread_id"),
                        span_id=state.get("span_id"),
                        conversation_id=state.get("conversation_id"),
                        model=_reviewer_model,
                        response=resp,
                        extra={"task_id": task_id},
                    )
                except Exception:  # noqa: BLE001
                    pass

                is_rejected = bool(re.search(r"STATUS:\s*\[?REJECTED\]?", resp_text, re.IGNORECASE))
                is_approved = bool(re.search(r"STATUS:\s*\[?APPROVED\]?", resp_text, re.IGNORECASE))

                if is_rejected or (not is_approved and "rejected" in resp_text.lower()):
                    review_passed = False
                    feedback_match = re.search(r"FEEDBACK:\s*(.*)", resp_text, re.DOTALL | re.IGNORECASE)
                    if feedback_match and feedback_match.group(1).strip():
                        feedback = feedback_match.group(1).strip()
                    else:
                        feedback = resp_text.strip()
                else:
                    review_passed = True
            except Exception as e:
                logs.append(f"[Reviewer] Warning: Reviewer LLM invocation failed: {str(e)}")

    merge_metadata: Dict[str, Any] = {}
    if review_passed:
        # Merge ephemeral worktree into base branch and tear down
        try:
            if hasattr(workspace_manager, "merge_and_teardown_result"):
                merge_metadata = workspace_manager.merge_and_teardown_result(ws)
                merge_summary = str(merge_metadata.get("summary") or "")
            else:
                merge_summary = workspace_manager.merge_and_teardown(ws)
            logs.append(f"[Reviewer] {merge_summary}")
        except Exception as e:
            logs.append(f"[Reviewer] Merge failed: {str(e)}")
            review_passed = False
            feedback = f"Git merge failed: {str(e)}"

    if review_passed:
        # Mark done in SQLite
        update_task_status(task_id, "done", plan_id, store=store)
        update_task_scratch_notes(
            task_id,
            "Approved and merged upon passing review and tests.",
            status="done",
            plan_id=plan_id,
            store=store,
        )
        logs.append(f"[Reviewer] Approved and marked {task_id} as done.")
        if telemetry:
            telemetry.log_orchestrator(
                f"Task '{task_id}' APPROVED and merged into '{ws.base_branch}'."
            )
        return {
            "review_status": "APPROVED",
            "attempt_count": 0,
            "current_task_id": "",
            "feedback": "",
            "merge_commit_sha": str(merge_metadata.get("merge_commit_sha") or ""),
            "merged_diff": str(merge_metadata.get("merged_diff") or ""),
            "merged_files": list(merge_metadata.get("merged_files") or []),
            "logs": logs,
        }

    if not feedback:
        feedback = parsed_feedback.format_feedback() or "Task validation or acceptance criteria failed."

    # Check circuit breaker limit (3 failed attempts)
    if attempts >= 3:
        logs.append(
            f"[Circuit Breaker] Max attempts ({attempts}) reached for {task_id}. Halting."
        )
        update_task_status(task_id, "blocked", plan_id, store=store)

        # 1. Preserve ephemeral worktree state on persistent branch circuit-breaker/<task_id>
        preserved_branch = f"circuit-breaker/{task_id}"
        try:
            workspace_manager.preserve_branch(ws, preserved_branch)
            logs.append(
                f"[Circuit Breaker] Preserved worktree on branch '{preserved_branch}'."
            )
        except Exception as e:
            logs.append(f"[Circuit Breaker] Warning: Failed to preserve branch: {str(e)}")

        # 2. Dump comprehensive failure diagnosis report into plan/issues.<task_id>.md
        task_spec = state.get("current_task") or read_task_spec(task_id, plan_id, store=store)
        issue_md_path = repo_root / "plan" / f"issues.{task_id}.md"
        write_circuit_breaker_issue(
            issue_path=issue_md_path,
            task_id=task_id,
            task_spec=task_spec,
            attempts=attempts,
            preserved_branch=preserved_branch,
            val_output=val_output,
            feedback=feedback,
            diff=state.get("diff", ""),
        )
        logs.append(f"[Circuit Breaker] Dumped failure report to {issue_md_path.name}.")

        if telemetry:
            telemetry.log_orchestrator(
                f"Circuit breaker tripped for '{task_id}' after {attempts} attempts. Preserved branch: {preserved_branch}. Dumped {issue_md_path.name}."
            )

        update_task_scratch_notes(
            task_id,
            f"Blocked: Circuit breaker tripped after {attempts} failed attempts. Preserved branch: {preserved_branch}. Diagnostics: {issue_md_path.name}",
            status="blocked",
            plan_id=plan_id,
            store=store,
        )

        return {
            "review_status": "BLOCKED",
            "current_task_id": "",
            "feedback": f"Circuit breaker tripped after {attempts} attempts. See {issue_md_path.name}:\n{feedback}",
            "logs": logs,
        }

    # Reject with actionable feedback for retry
    logs.append(f"[Reviewer] REJECTED {task_id} (Attempt {attempts}). Structured diagnostics:\n{feedback}")
    if telemetry:
        telemetry.log_orchestrator(
            f"Task '{task_id}' REJECTED on attempt {attempts}. Rework feedback:\n{feedback}"
        )
    update_task_scratch_notes(
        task_id,
        f"Rejected on attempt {attempts}:\n{feedback}",
        status="in_progress",
        plan_id=plan_id,
        store=store,
    )
    return {
        "review_status": "REJECTED",
        "feedback": feedback,
        "logs": logs,
    }
