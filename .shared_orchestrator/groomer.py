"""Human-in-the-Loop Backlog Groomer implementation."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from langgraph.types import interrupt

from config import config
from models import get_model_for_role, load_role_prompt

try:
    from plan_manager import apply_proposed_plan, load_plan_data, read_task_spec
    from state import AgentState
except ImportError:
    from .plan_manager import apply_proposed_plan, load_plan_data, read_task_spec
    from .state import AgentState


KNOWN_CREDENTIAL_MAP: Dict[str, str] = {
    "polygon": "POLYGON_API_KEY",
    "alpaca": "ALPACA_API_KEY",
    "openai": "OPENAI_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "firebase": "FIREBASE_TOKEN",
    "aws": "AWS_ACCESS_KEY_ID",
    "s3": "AWS_ACCESS_KEY_ID",
    "stripe": "STRIPE_API_KEY",
    "postgres": "DATABASE_URL",
    "redis": "REDIS_URL",
}


def generate_subtask_id_and_title(
    parent_id: str, parent_title: str, reqs_chunk: List[str], fallback_num: int
) -> Tuple[str, str]:
    """Generate a semantically meaningful ID and title for a subtask based on its requirements."""
    if not reqs_chunk:
        return f"{parent_id}-step{fallback_num}", f"{parent_title} (Step {fallback_num})"

    first_req = reqs_chunk[0]
    cleaned = re.sub(r"[^a-zA-Z0-9\s]", "", first_req).strip().lower()
    stopwords = {
        "the", "a", "an", "for", "to", "in", "and", "or", "of", "with", "at", "by", "from", "on",
        "is", "are", "be", "this", "that", "it", "as", "create", "implement", "define", "add", "setup",
        "support", "supported", "required"
    }
    words = [w for w in cleaned.split() if w not in stopwords and len(w) > 2]
    slug = "-".join(words[:2]) if words else f"step{fallback_num}"
    sub_id = f"{parent_id}-{slug}"

    summary_title = first_req.split(".")[0].strip()
    if len(summary_title) > 45:
        summary_title = summary_title[:45].rsplit(" ", 1)[0] + "..."
    sub_title = f"{parent_title}: {summary_title}"
    return sub_id, sub_title


def extract_json_block(text: str) -> Optional[dict]:
    """Extract and parse a JSON code block or JSON object from model response text."""
    match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if match:
        try:
            return json.loads(match.group(1))
        except Exception:
            pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(text[start : end + 1])
        except Exception:
            pass
    return None


def groomer_node_exec(
    state: AgentState,
    plan_id: str,
    telemetry: Optional[Any] = None,
    store: Optional[Any] = None,
) -> Dict[str, Any]:
    """Pre-flight backlog groomer node execution."""
    # If looping back with prior proposed plan and human feedback, apply approved plan updates first
    proposed_plan = state.get("proposed_plan")
    human_feedback = state.get("groomer_feedback", "").strip()
    target_ids = list(state.get("target_task_ids") or [])
    if proposed_plan and not proposed_plan.get("applied") and human_feedback:
        expanded = apply_proposed_plan(plan_id, proposed_plan, store=store)
        if target_ids and expanded:
            updated_targets: List[str] = []
            for tid in target_ids:
                updated_targets.extend(expanded.get(tid, [tid]))
            target_ids = updated_targets

    data = load_plan_data(plan_id, store=store)
    if data is None:
        return {
            "logs": state.get("logs", [])
            + ["[Groomer] No plan found in SQLite; skipping grooming pre-flight."],
        }
    tasks = data.get("tasks", [])

    pending_tasks = [t for t in tasks if t.get("status") == "pending"]
    if target_ids:
        target_set = set(target_ids)
        pending_tasks = [t for t in pending_tasks if t.get("id") in target_set]
    all_task_ids = {t["id"] for t in tasks}

    # Parse prior human feedback if looping back from human_review
    human_feedback = state.get("groomer_feedback", "").strip()
    if human_feedback:
        cred_matches = re.findall(r"([A-Za-z0-9_]+)\s*[:=]\s*([^\s,]+)", human_feedback)
        for k, v in cred_matches:
            os.environ[k] = v

    sanity_issues: List[Dict[str, str]] = []
    missing_credentials: List[Dict[str, str]] = []
    proposed_decompositions: Dict[str, Any] = {}
    decision_forks: Dict[str, str] = {}
    scope_gaps: List[str] = []
    grooming_report = ""

    # Check if LLM agent can be invoked
    groomer_valid = config.validate_keys(["groomer"]).get("groomer", False)
    llm_succeeded = False

    if groomer_valid and pending_tasks:
        try:
            system_prompt = load_role_prompt("groomer")
            model = get_model_for_role("groomer")

            backlog_payload = [
                {
                    "id": t["id"],
                    "title": t.get("title", t["id"]),
                    "phase": t.get("phase", "backlog"),
                    "status": t.get("status"),
                    "depends_on": t.get("depends_on", []),
                    "requirements": read_task_spec(t["id"], plan_id, store=store).get("requirements")
                    or t.get("requirements", []),
                    "context": read_task_spec(t["id"], plan_id, store=store).get("context")
                    or t.get("context", []),
                }
                for t in pending_tasks
            ]

            user_prompt = (
                "Please review and groom the following pending task backlog before autonomous execution.\n\n"
                "RUNTIME ENVIRONMENT CONTEXT:\n"
                "- Execution Platform: Headless Linux Docker container (Ubuntu/Debian, JDK, Android command-line tools)\n"
                "- Architecture: Standard CPU execution only (no GPU/CUDA)\n"
                "- Hardware: NO physical USB devices attached, NO real physical phones, NO real hardware sensors\n"
                "- Emulation: Headless Docker cannot run heavy multi-device emulator matrices; recommend Robolectric or unit tests with mock sensor managers\n"
                "- Deployment: No interactive browser / 2FA console access (Google Play Console, Apple App Store); focus on building and signing release artifacts\n\n"
                + (f"PRIOR HUMAN FEEDBACK / INSTRUCTIONS:\n{human_feedback}\n\n" if human_feedback else "")
                + f"PENDING BACKLOG TASKS:\n{json.dumps(backlog_payload, indent=2)}\n\n"
                "Provide your human-readable review report following the required format, followed by the ```json ... ``` proposal block."
            )

            resp = model.invoke([("system", system_prompt), ("human", user_prompt)])
            resp_text = str(resp.content) if hasattr(resp, "content") else str(resp)

            parsed_json = extract_json_block(resp_text)
            if parsed_json and isinstance(parsed_json, dict):
                proposed_decompositions = parsed_json.get("decompositions", {})
                decision_forks = parsed_json.get("pinned_decisions", {})
                missing_credentials = parsed_json.get("missing_credentials", [])
                sanity_issues = parsed_json.get("sanity_issues", [])
                scope_gaps = parsed_json.get("scope_gaps", [])

                json_idx = resp_text.find("```json")
                if json_idx != -1:
                    grooming_report = resp_text[:json_idx].strip()
                else:
                    grooming_report = resp_text.strip()
                llm_succeeded = True
            else:
                grooming_report = resp_text.strip()
                llm_succeeded = True
        except Exception:
            llm_succeeded = False

    if not llm_succeeded:
        # Deterministic baseline validation (offline / tests fallback)
        for task in pending_tasks:
            task_id = task["id"]
            spec = read_task_spec(task_id, plan_id, store=store)
            reqs = spec.get("requirements") or task.get("requirements") or []
            context = spec.get("context") or task.get("context") or []
            deps = task.get("depends_on", [])

            reqs_text = " ".join(reqs).lower()
            spec_text = (json.dumps(spec) + " " + json.dumps(task)).lower()

            # 1. Physics & Sanity Check
            if not reqs:
                sanity_issues.append({
                    "task_id": task_id,
                    "level": "ERROR",
                    "reason": "Task has empty requirements / no acceptance criteria defined.",
                })
            if any(term in reqs_text for term in ["cuda", "gpu"]):
                sanity_issues.append({
                    "task_id": task_id,
                    "level": "WARNING",
                    "reason": "Requires GPU/CUDA acceleration, but execution container is standard headless CPU.",
                })

            # Causality
            for dep in deps:
                if dep not in all_task_ids:
                    sanity_issues.append({
                        "task_id": task_id,
                        "level": "ERROR",
                        "reason": f"Depends on nonexistent task '{dep}'.",
                    })

            # 2. Infrastructure & Credential Provisioning
            for service, env_var in KNOWN_CREDENTIAL_MAP.items():
                if service in spec_text or service in task_id.lower():
                    val = os.getenv(env_var)
                    if not val or val.startswith("sk-placeholder") or val == "placeholder":
                        missing_credentials.append({
                            "task_id": task_id,
                            "service": service,
                            "env_var": env_var,
                        })

            # 3. Explicit Decomposition (Only if task explicitly requests decompose: true)
            if task.get("decompose", False):
                mid = max(1, len(reqs) // 2)
                sub_id_1, sub_title_1 = generate_subtask_id_and_title(
                    task_id, task.get("title", task_id), reqs[:mid], 1
                )
                sub_id_2, sub_title_2 = generate_subtask_id_and_title(
                    task_id, task.get("title", task_id), reqs[mid:], 2
                )

                part1_task = {
                    "id": sub_id_1,
                    "title": sub_title_1,
                    "phase": task.get("phase", "backlog"),
                    "status": "pending",
                    "requirements": reqs[:mid],
                    "context": context,
                    "depends_on": list(deps),
                    "notes": f"Decomposed from {task_id}",
                }
                part2_task = {
                    "id": sub_id_2,
                    "title": sub_title_2,
                    "phase": task.get("phase", "backlog"),
                    "status": "pending",
                    "requirements": reqs[mid:],
                    "context": context,
                    "depends_on": [sub_id_1],
                    "notes": f"Decomposed from {task_id}",
                }
                proposed_decompositions[task_id] = [part1_task, part2_task]

            # 4. Decision Pinning
            for decision_kw in ["choose a", "select a", "either", "or redis", "in-memory vs"]:
                if decision_kw in reqs_text:
                    decision_forks[task_id] = "Default to lightweight in-memory / local implementation for v1."

            # 5. Missing Scope & Gaps
            if any(term in reqs_text for term in ["database model", "sqlalchemy"]):
                has_migration = any(
                    "migration" in t.get("id", "").lower() or "schema" in t.get("id", "").lower()
                    for t in tasks
                )
                if not has_migration:
                    scope_gaps.append(
                        f"Task '{task_id}' defines database models, but no migration or database initialization task exists."
                    )

        # Build report for fallback
        report_lines = [
            "================================================================================",
            "🧹 BACKLOG GROOMER: PRE-FLIGHT ANALYSIS & RECOMMENDATIONS",
            "================================================================================",
            f"📋 Backlog: {len(tasks)} total tasks ({len(pending_tasks)} pending).",
            "",
            "🚨 1. PHYSICS & SANITY CHECK:",
        ]
        if sanity_issues:
            for issue in sanity_issues:
                prefix = "❌ [IMPOSSIBLE/ERROR]" if issue["level"] == "ERROR" else "⚠️  [WARNING]"
                report_lines.append(f"   - {prefix} Task '{issue['task_id']}': {issue['reason']}")
        else:
            report_lines.append("   - ✅ All pending tasks satisfy basic feasibility and causality constraints.")

        report_lines.append("\n🔑 2. INFRASTRUCTURE & CREDENTIALS:")
        if missing_credentials:
            for cred in missing_credentials:
                report_lines.append(
                    f"   - ⚠️  Task '{cred['task_id']}' references '{cred['service']}': "
                    f"Credential '{cred['env_var']}' is currently missing or placeholder."
                )
            report_lines.append("     👉 Recommendation: Supply credential in .env or provide in response below.")
        else:
            report_lines.append("   - ✅ No unconfigured 3rd-party credentials required.")

        report_lines.append("\n✂️  3. PROPOSED TASK DECOMPOSITIONS:")
        if proposed_decompositions:
            for orig_id, d_info in proposed_decompositions.items():
                subtasks = d_info if isinstance(d_info, list) else d_info.get("subtasks", [])
                st_names = [st["id"] for st in subtasks]
                report_lines.append(f"   - Task '{orig_id}' -> Propose split into {st_names}")
        else:
            report_lines.append("   - ✅ All pending tasks are atomic and within complexity bounds.")

        report_lines.append("\n🎯 4. DECISIONS TO PIN DOWN:")
        if decision_forks:
            for tid, desc in decision_forks.items():
                report_lines.append(f"   - Task '{tid}': {desc}")
        else:
            report_lines.append("   - ✅ No open architectural forks detected.")

        report_lines.append("\n🔍 5. MISSING SCOPE & GAPS:")
        if scope_gaps:
            for gap in scope_gaps:
                report_lines.append(f"   - ⚠️  {gap}")
        else:
            report_lines.append("   - ✅ No missing prerequisite tasks or schema gaps detected.")

        report_lines.append("================================================================================")
        if human_feedback:
            report_lines.append(f"📝 Incorporating prior human feedback: '{human_feedback}'")
            report_lines.append("================================================================================")

        grooming_report = "\n".join(report_lines)

    if human_feedback and not decision_forks.get("human_guidance"):
        decision_forks["human_guidance"] = human_feedback

    proposed_plan = {
        "applied": False,
        "decompositions": proposed_decompositions,
        "pinned_decisions": decision_forks,
        "missing_credentials": missing_credentials,
    }

    grooming_summary = {
        "total_tasks": len(tasks),
        "pending_count": len(pending_tasks),
        "sanity_issues": sanity_issues,
        "missing_credentials": missing_credentials,
        "decompositions": list(proposed_decompositions.keys()),
        "decision_forks": decision_forks,
        "scope_gaps": scope_gaps,
    }

    if telemetry:
        telemetry.log_orchestrator(
            f"[Groomer] Evaluated {len(pending_tasks)} pending tasks. "
            f"Decompositions: {list(proposed_decompositions.keys())}. "
            f"Missing creds: {[c['env_var'] for c in missing_credentials]}."
        )

    logs = state.get("logs", []) + [
        f"[Groomer] Backlog analysis complete: {len(proposed_decompositions)} decomposition(s) proposed."
    ]

    return {
        "tasks": tasks,
        "grooming_summary": grooming_summary,
        "grooming_report": grooming_report,
        "proposed_plan": proposed_plan,
        "logs": logs,
    }


def human_review_node_exec(
    state: AgentState,
    interactive: bool = False,
) -> Dict[str, Any]:
    """Human-in-the-loop review interrupt node execution."""
    report = state.get("grooming_report", "Backlog grooming complete.")

    if interactive:
        user_response = interrupt(report)
        user_clean = str(user_response).strip().lower()
        if user_clean in ("", "accept", "yes", "y", "ok", "proceed", "1"):
            return {
                "groomer_approved": True,
                "groomer_feedback": "",
                "logs": state.get("logs", [])
                + ["[Human Review] Backlog grooming approved by user."],
            }
        else:
            return {
                "groomer_approved": False,
                "groomer_feedback": str(user_response).strip(),
                "logs": state.get("logs", [])
                + [f"[Human Review] User provided feedback: {user_response}"],
            }
    else:
        feedback = state.get("groomer_feedback", "")
        if feedback and not state.get("groomer_approved"):
            return {
                "groomer_approved": True,
                "logs": state.get("logs", [])
                + ["[Human Review] Feedback incorporated and approved in test mode."],
            }
        return {
            "groomer_approved": True,
            "groomer_feedback": "",
            "logs": state.get("logs", [])
            + ["[Human Review] Auto-accepted in non-interactive mode."],
        }
