"""Front-door Interactive Planning Agent ahead of the LangGraph orchestrator.

Translates user intent into prioritized, dependency-ordered SQLite plan entries
(`plans`, `tasks`, `task_dependencies`) and optionally synchronizes `progress.json`.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from config import config
from models import get_model_for_role, load_role_prompt
from plan_store import PlanStore


PlannerLLMCallback = Callable[[str, Dict[str, Any], Sequence[Dict[str, Any]], str], List[Dict[str, Any]]]


def _slugify_task_id(text: str, index: int, existing_ids: set[str]) -> str:
    stopwords = {
        "the", "a", "an", "to", "for", "with", "and", "or", "in", "on", "of",
        "build", "implement", "create", "add", "please", "we", "need", "should",
    }
    words = [
        w
        for w in re.findall(r"[a-z0-9]+", text.lower())
        if w not in stopwords and len(w) > 1
    ]
    base = "-".join(words[:4]) if words else f"planned-task-{index}"
    candidate = base
    suffix = 2
    while candidate in existing_ids:
        candidate = f"{base}-{suffix}"
        suffix += 1
    return candidate


def _extract_json_tasks_from_response(raw_text: str) -> Optional[List[Dict[str, Any]]]:
    fenced = re.search(r"```(?:json)?\s*([\[\{].*?[\]\}])\s*```", raw_text, re.DOTALL | re.IGNORECASE)
    body = fenced.group(1) if fenced else raw_text.strip()
    try:
        parsed = json.loads(body)
    except Exception:
        obj_match = re.search(r"\{.*\}", body, re.DOTALL)
        if not obj_match:
            return None
        try:
            parsed = json.loads(obj_match.group(0))
        except Exception:
            return None

    if isinstance(parsed, list):
        return [item for item in parsed if isinstance(item, dict)]
    if isinstance(parsed, dict) and isinstance(parsed.get("tasks"), list):
        return [item for item in parsed["tasks"] if isinstance(item, dict)]
    return None


class PlanningAgent:
    """Front-door planning agent translating user intent into prioritized SQLite tasks."""

    def __init__(
        self,
        plan_store: PlanStore,
        *,
        llm_generator: Optional[PlannerLLMCallback] = None,
    ) -> None:
        self.plan_store = plan_store
        self.llm_generator = llm_generator

    def _propose_via_llm(
        self,
        user_intent: str,
        project: Dict[str, Any],
        existing_tasks: Sequence[Dict[str, Any]],
        refinement_feedback: str = "",
    ) -> Optional[List[Dict[str, Any]]]:
        if not config.validate_keys(["planner"]).get("planner", False):
            return None
        try:
            sys_prompt = load_role_prompt("planner")
            model = get_model_for_role("planner", temperature=0.0)
            existing_summary = [
                {"id": t["id"], "title": t.get("title"), "status": t.get("status")}
                for t in existing_tasks
            ]
            prompt = (
                f"Project: {project.get('name')} ({project.get('path')})\n"
                f"Existing tasks in plan:\n{json.dumps(existing_summary, indent=2)}\n\n"
                f"User Goal / Intent:\n{user_intent}\n\n"
                + (f"Refinement Instructions:\n{refinement_feedback}\n\n" if refinement_feedback else "")
                + "Translate the user's intent into an ordered JSON object `{\"tasks\": [...]}` where each task has:\n"
                '{"id": "kebab-case-id", "title": "...", "phase": "phase-1", "status": "pending", '
                '"requirements": ["..."], "context": ["..."], "depends_on": [...], "notes": ""}\n'
                "Order tasks strictly in priority execution sequence."
            )
            resp = model.invoke([("system", sys_prompt), ("human", prompt)])
            raw_text = str(resp.content) if hasattr(resp, "content") else str(resp)
            return _extract_json_tasks_from_response(raw_text)
        except Exception:
            return None

    def _propose_deterministically(
        self,
        user_intent: str,
        existing_tasks: Sequence[Dict[str, Any]],
        refinement_feedback: str = "",
    ) -> List[Dict[str, Any]]:
        combined = user_intent.strip()
        if refinement_feedback.strip():
            combined = f"{combined}; {refinement_feedback.strip()}"

        # Split bullets, numbered items, or semicolon/then-separated clauses into sequential steps
        raw_clauses = re.split(
            r"(?:\r?\n\s*(?:[-*•]|\d+[.)])\s*)|(?:\s*;\s*)|(?:\s+\bthen\b\s+)",
            combined,
            flags=re.IGNORECASE,
        )
        clauses = [re.sub(r"^\s*(?:[-*•]|\d+[.)])\s*", "", c).strip(" .") for c in raw_clauses]
        clauses = [c for c in clauses if c]
        if not clauses and combined:
            clauses = [combined]

        used_ids = {str(t["id"]) for t in existing_tasks}
        last_existing_pending = next(
            (str(t["id"]) for t in reversed(existing_tasks) if t.get("status") != "done"),
            None,
        )

        generated: List[Dict[str, Any]] = []
        prev_task_id: Optional[str] = last_existing_pending
        for idx, clause in enumerate(clauses, start=1):
            tid = _slugify_task_id(clause, idx, used_ids)
            used_ids.add(tid)
            title = clause[0].upper() + clause[1:] if len(clause) > 1 else clause.upper()
            if len(title) > 72:
                title = title[:69].rsplit(" ", 1)[0] + "..."

            # Infer rough context hints if file paths or modules are mentioned
            path_hints = re.findall(r"[A-Za-z0-9_./-]+\.[A-Za-z0-9]+", clause)
            context = path_hints if path_hints else ["**"]

            task_entry: Dict[str, Any] = {
                "id": tid,
                "title": title,
                "phase": f"phase-{idx}-planned",
                "status": "pending",
                "requirements": [
                    f"Implement: {clause}.",
                    "Add automated tests validating the new behavior.",
                ],
                "context": context,
                "depends_on": [prev_task_id] if prev_task_id else [],
                "notes": "Created by front-door PlanningAgent.",
            }
            generated.append(task_entry)
            prev_task_id = tid

        return generated

    def normalize_proposed_tasks(
        self,
        raw_tasks: Sequence[Dict[str, Any]],
        existing_tasks: Sequence[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Normalize and sanitize proposed task dicts so IDs, statuses, and dependencies are valid."""
        used_ids = {str(t["id"]) for t in existing_tasks}
        normalized: List[Dict[str, Any]] = []

        for idx, raw in enumerate(raw_tasks, start=1):
            raw_id = str(raw.get("id") or raw.get("task_id") or "").strip()
            title = str(raw.get("title") or raw.get("instructions") or raw_id or f"Task {idx}").strip()
            tid = (
                re.sub(r"[^a-z0-9-]+", "-", raw_id.lower()).strip("-")
                if raw_id
                else _slugify_task_id(title, idx, used_ids)
            )
            if not tid or tid in used_ids:
                tid = _slugify_task_id(title, idx, used_ids)
            used_ids.add(tid)

            reqs = raw.get("requirements")
            if not reqs:
                instr = str(raw.get("instructions") or title).strip()
                reqs = [instr] if instr else [title]

            ctx = raw.get("context") or raw.get("target_files") or ["**"]
            raw_deps = raw.get("depends_on") or []
            valid_deps = [str(d) for d in raw_deps if str(d) in used_ids and str(d) != tid]

            normalized.append(
                {
                    "id": tid,
                    "title": title,
                    "phase": str(raw.get("phase") or f"phase-{idx}-planned"),
                    "status": "pending",
                    "requirements": [str(r) for r in reqs],
                    "context": [str(c) for c in ctx],
                    "depends_on": valid_deps,
                    "notes": str(raw.get("notes") or "Created by front-door PlanningAgent."),
                }
            )
        return normalized

    def generate_plan_entries(
        self,
        user_intent: str,
        project: Dict[str, Any],
        *,
        refinement_feedback: str = "",
    ) -> List[Dict[str, Any]]:
        """Translate user intent into prioritized pending task entries without persisting yet."""
        if not user_intent or not user_intent.strip():
            return []

        plan_id = str(project.get("plan_id") or project["id"])
        existing_tasks = self.plan_store.list_tasks(plan_id)

        raw_proposed: Optional[List[Dict[str, Any]]] = None
        if self.llm_generator is not None:
            raw_proposed = self.llm_generator(
                user_intent, project, existing_tasks, refinement_feedback
            )
        if raw_proposed is None:
            raw_proposed = self._propose_via_llm(
                user_intent, project, existing_tasks, refinement_feedback
            )
        if raw_proposed is not None:
            return self.normalize_proposed_tasks(raw_proposed, existing_tasks)

        return self._propose_deterministically(
            user_intent, existing_tasks, refinement_feedback=refinement_feedback
        )

    def commit_plan_entries(
        self,
        project: Dict[str, Any],
        new_tasks: Sequence[Dict[str, Any]],
        *,
        sync_progress_json: bool = True,
    ) -> List[Dict[str, Any]]:
        """Append prioritized tasks into the SQLite plan store and optionally export progress.json."""
        plan_id = str(project.get("plan_id") or project["id"])
        proj_id = str(project["id"])
        proj_path = Path(project["path"]).resolve()
        progress_file = proj_path / "plan" / "progress.json"

        self.plan_store.upsert_plan(
            plan_id,
            project=proj_id,
            description=str(project.get("description") or ""),
            source_path=str(progress_file),
        )

        existing = self.plan_store.list_tasks(plan_id)
        base_pos = len(existing)
        persisted: List[Dict[str, Any]] = []
        for offset, task in enumerate(new_tasks):
            saved = self.plan_store.upsert_task(
                plan_id,
                task,
                position=base_pos + offset,
                author="planning_agent",
            )
            persisted.append(saved)

        if sync_progress_json:
            self.plan_store.export_to_progress_json(plan_id, progress_file)

        return persisted

    def run_interactive_planning(
        self,
        project: Dict[str, Any],
        *,
        input_fn: Callable[[str], str] = input,
        output_fn: Callable[[str], None] = print,
        initial_intent: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Interactive planning session that translates user intent into committed SQLite tasks."""
        output_fn("\n==================================================")
        output_fn(f"🗺️  Interactive Planning Agent — Project: {project['name']}")
        output_fn("==================================================")

        intent = (initial_intent or "").strip()
        if not intent:
            intent = input_fn(
                "Describe what you want to build or improve (separate steps with ';' or 'then', or 'q' to cancel): "
            ).strip()
        if not intent or intent.lower() in {"q", "quit", "cancel", "exit"}:
            output_fn("Planning cancelled.")
            return []

        refinement = ""
        while True:
            proposed = self.generate_plan_entries(
                intent,
                project,
                refinement_feedback=refinement,
            )
            output_fn("\nProposed Prioritized Plan Entries:")
            for idx, task in enumerate(proposed, start=1):
                deps = f" (depends_on: {', '.join(task['depends_on'])})" if task.get("depends_on") else ""
                output_fn(f"  {idx}. [{task['id']}] {task['title']}{deps}")
                for req in task.get("requirements", []):
                    output_fn(f"       - {req}")

            decision = input_fn(
                "\nPress [Enter] / 'accept' to save to SQLite plan, 'q' to cancel, or type refinement notes: "
            ).strip()
            if not decision or decision.lower() in {"accept", "y", "yes", "save"}:
                saved = self.commit_plan_entries(project, proposed, sync_progress_json=True)
                output_fn(f"✅ Saved {len(saved)} new task(s) into SQLite plan '{project.get('plan_id') or project['id']}'.")
                return saved
            if decision.lower() in {"q", "quit", "cancel", "exit", "no", "n"}:
                output_fn("Planning discarded.")
                return []
            refinement = f"{refinement}; {decision}".strip("; ")
