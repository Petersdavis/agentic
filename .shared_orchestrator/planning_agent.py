"""Interactive SQLite Planning Agent ahead of the LangGraph orchestrator.

Provides a flexible, conversational agent loop with full freedom to inspect and
execute SQL / Python against the SQLite plan store (`plans`, `tasks`,
`task_dependencies`, `task_notes`), update task states, add/edit/reorder/delete
tasks, inspect project files, and pick specific tasks for orchestrator execution.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import sqlite3
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import tool

from config import config
from memory import MemorySubsystem, format_memories_for_prompt
from models import get_model_for_role, load_role_prompt
from plan_store import PlanStore, STANDARD_STATUS_VALUES
from project_registry import format_plan_tasks_table


PlannerLLMCallback = Callable[
    [str, Dict[str, Any], Sequence[Dict[str, Any]]], List[Dict[str, Any]]
]


@dataclass
class PlanningSessionResult:
    """Summary returned when an interactive planning session finishes."""

    plan_id: str
    selected_task_ids: List[str] = field(default_factory=list)
    launch_execution: Optional[bool] = None
    mutated_task_ids: List[str] = field(default_factory=list)
    turns: int = 0
    draft_tasks: List[Dict[str, Any]] = field(default_factory=list)
    groomed_tasks: List[Dict[str, Any]] = field(default_factory=list)
    current_request: Optional[str] = None


class _LazyTransactionalConnection:
    """Lazily opens a SQLite connection on first use, committing on exit or rolling back on error."""

    def __init__(self, plan_store: PlanStore) -> None:
        self._store = plan_store.store
        self._conn: Optional[sqlite3.Connection] = None
        self._in_tx = False

    def _ensure(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = self._store._open_raw_connection()
            self._conn.execute("BEGIN IMMEDIATE;")
            self._in_tx = True
        return self._conn

    def commit_if_open(self) -> None:
        if self._conn is not None and self._in_tx:
            self._conn.commit()
            self._in_tx = False

    def rollback_if_open(self) -> None:
        if self._conn is not None and self._in_tx:
            self._conn.rollback()
            self._in_tx = False

    def close(self) -> None:
        if self._conn is not None and not self._store._is_memory:
            self._conn.close()
        self._conn = None
        self._in_tx = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ensure(), name)


def _slugify_task_id(text: str, index: int, existing_ids: set[str]) -> str:
    stopwords = {
        "the", "a", "an", "to", "for", "with", "and", "or", "in", "on", "of",
        "build", "implement", "create", "add", "please", "we", "need", "should",
        "task",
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
    fenced = re.search(
        r"```(?:json)?\s*([\[\{].*?[\]\}])\s*```",
        raw_text,
        re.DOTALL | re.IGNORECASE,
    )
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


def build_interactive_planner_system_prompt(
    project: Dict[str, Any],
    plan_id: str,
    db_path: str | Path,
) -> str:
    """Build the system prompt giving the interactive planner full SQLite schema & tool context."""
    base_role = load_role_prompt("planner")
    schema_reference = f"""
## ACTIVE PROJECT & SQLITE DATABASE CONTEXT
- **Project Name:** {project.get('name')} (id: `{project.get('id')}`)
- **Project Path:** `{project.get('path')}`
- **Active Plan ID:** `{plan_id}`
- **SQLite Database:** `{db_path}`

### Core SQLite Tables in `orchestrator.db`
1. `plans(id TEXT PK, project TEXT, title TEXT, description TEXT, status_values_json TEXT, source_path TEXT, metadata_json TEXT, created_at TEXT, updated_at TEXT)`
2. `tasks(plan_id TEXT, id TEXT, position INTEGER, title TEXT, phase TEXT, status TEXT CHECK(status IN ('pending','in_progress','blocked','review','done')), requirements_json TEXT, context_json TEXT, notes TEXT, metadata_json TEXT, created_at TEXT, updated_at TEXT, PRIMARY KEY (plan_id, id))`
3. `task_dependencies(plan_id TEXT, task_id TEXT, depends_on_id TEXT, dep_order INTEGER, PRIMARY KEY (plan_id, task_id, depends_on_id))`
4. `task_notes(id INTEGER PK AUTOINCREMENT, plan_id TEXT, task_id TEXT, author TEXT, status_at_note TEXT, content TEXT, created_at TEXT)`
5. `projects(id TEXT PK, name TEXT UNIQUE, path TEXT UNIQUE, description TEXT, default_image TEXT, plan_id TEXT, metadata_json TEXT, created_at TEXT, updated_at TEXT)`
6. `memories(id TEXT PK, project TEXT, scope TEXT, category TEXT, content TEXT, summary TEXT, tags_json TEXT, metadata_json TEXT, status TEXT, version INTEGER, created_at TEXT, updated_at TEXT)`

### Tool Usage Guidance
- Use `list_plan_tasks`, `get_task_details`, `upsert_plan_task`, `update_task_state`, `reorder_plan_tasks`, and `delete_plan_task` for clean structured plan operations.
- Whenever you need custom queries, joins, bulk updates, schema inspection, or programmatic transformations, freely use `execute_sqlite` (raw SQL) or `execute_sqlite_python` (Python with `conn`, `plan_store`, `store`, `plan_id`, `project`, `pick_tasks`).
- When the user asks to work on, select, or run specific task(s), call `pick_tasks_to_work_on` with those task IDs (and set `run_now=True` if they want to start execution right away).
- Always scope queries/mutations to `plan_id = '{plan_id}'` unless the user explicitly asks about cross-project tables.
- Respond concisely and clearly confirm any SQLite changes or selected tasks.
""".strip()
    return f"{base_role}\n\n{schema_reference}"


class PlanningAgent:
    """Interactive SQLite planning agent with tool-calling, SQL/Python execution, and task picking."""

    def __init__(
        self,
        plan_store: PlanStore,
        *,
        llm_generator: Optional[PlannerLLMCallback] = None,
        agent_model: Optional[Any] = None,
        memory_subsystem: Optional[MemorySubsystem] = None,
    ) -> None:
        self.plan_store = plan_store
        self.llm_generator = llm_generator
        self.agent_model = agent_model
        self.memory_subsystem = memory_subsystem

    # ------------------------------------------------------------------
    # Task Resolution & Formatting Helpers
    # ------------------------------------------------------------------

    def resolve_task_ref(self, plan_id: str, ref: str) -> Optional[Dict[str, Any]]:
        """Resolve a task by exact ID, 1-based `#index`/`index`, case-insensitive ID, or unique substring."""
        cleaned = str(ref or "").strip()
        if not cleaned:
            return None
        tasks = self.plan_store.list_tasks(plan_id)
        if not tasks:
            return None

        # Exact match
        for t in tasks:
            if t["id"] == cleaned:
                return t

        # 1-based numeric index (e.g. "1" or "#1")
        idx_str = cleaned[1:] if cleaned.startswith("#") else cleaned
        if idx_str.isdigit():
            idx = int(idx_str) - 1
            if 0 <= idx < len(tasks):
                return tasks[idx]

        # Case-insensitive exact match
        low = cleaned.lower()
        for t in tasks:
            if t["id"].lower() == low:
                return t

        # Unique substring match on ID or title
        matches = [
            t
            for t in tasks
            if low in t["id"].lower() or low in str(t.get("title") or "").lower()
        ]
        if len(matches) == 1:
            return matches[0]
        return None

    def pick_tasks(
        self,
        plan_id: str,
        task_refs: Sequence[str],
        *,
        session: Optional[PlanningSessionResult] = None,
        reset_to_pending: bool = True,
        run_now: bool = False,
    ) -> Dict[str, Any]:
        """Resolve and mark specific tasks as picked for execution, optionally resetting status to pending."""
        resolved_ids: List[str] = []
        unresolved: List[str] = []
        reset_ids: List[str] = []

        for raw_ref in task_refs:
            for part in re.split(r"[\s,]+", str(raw_ref).strip()):
                if not part:
                    continue
                task = self.resolve_task_ref(plan_id, part)
                if task is None:
                    unresolved.append(part)
                    continue
                tid = task["id"]
                if tid not in resolved_ids:
                    resolved_ids.append(tid)
                if reset_to_pending and task.get("status") != "pending":
                    self.plan_store.update_task_status_and_notes(
                        plan_id,
                        tid,
                        status="pending",
                        notes=f"Reset to pending when picked for execution (was {task.get('status')}).",
                        author="planning_agent",
                    )
                    reset_ids.append(tid)

        if session is not None:
            if resolved_ids:
                session.selected_task_ids = list(resolved_ids)
                for tid in resolved_ids:
                    if tid not in session.mutated_task_ids and tid in reset_ids:
                        session.mutated_task_ids.append(tid)
            if run_now and resolved_ids:
                session.launch_execution = True

        return {
            "selected_task_ids": resolved_ids,
            "reset_to_pending": reset_ids,
            "unresolved": unresolved,
            "run_now": bool(run_now and resolved_ids),
        }

    # ------------------------------------------------------------------
    # Tool Factory for Conversational LLM Mode
    # ------------------------------------------------------------------

    def build_tools(
        self,
        project: Dict[str, Any],
        session: PlanningSessionResult,
    ) -> List[Any]:
        """Construct LangChain tools bound to `self.plan_store`, `project`, and `session`."""
        plan_id = session.plan_id
        proj_root = Path(project["path"]).resolve()
        agent_self = self

        def _record_mutation(tid: str) -> None:
            if tid and tid not in session.mutated_task_ids:
                session.mutated_task_ids.append(tid)

        @tool
        def list_plan_tasks(status: str = "") -> str:
            """List tasks in the current project's SQLite plan. Optionally filter by status ('pending', 'in_progress', 'blocked', 'review', 'done')."""
            filt = status.strip().lower() if status and status.strip() else None
            if filt and filt not in STANDARD_STATUS_VALUES:
                return f"Error: Invalid status {filt!r}. Valid statuses: {STANDARD_STATUS_VALUES}"
            tasks = agent_self.plan_store.list_tasks(plan_id, status=filt)
            return format_plan_tasks_table(tasks, selected_task_ids=session.selected_task_ids)

        @tool
        def get_task_details(task_id: str) -> str:
            """Get full JSON specification and note history for a task (by ID or 1-based #index)."""
            found = agent_self.resolve_task_ref(plan_id, task_id)
            if found is None:
                return f"Error: Task {task_id!r} not found in plan {plan_id!r}."
            notes = agent_self.plan_store.get_task_notes_history(plan_id, found["id"])
            return json.dumps({"task": found, "notes_history": notes}, indent=2)

        @tool
        def upsert_plan_task(
            task_id: str,
            title: str,
            phase: str = "backlog",
            status: str = "pending",
            requirements: Optional[List[str]] = None,
            context: Optional[List[str]] = None,
            depends_on: Optional[List[str]] = None,
            notes: str = "",
            position: Optional[int] = None,
        ) -> str:
            """Create a new task or replace an existing task in the SQLite plan."""
            clean_status = status.strip().lower()
            if clean_status not in STANDARD_STATUS_VALUES:
                return f"Error: Invalid status {status!r}. Must be one of {STANDARD_STATUS_VALUES}."
            clean_id = re.sub(r"[^a-z0-9_-]+", "-", task_id.strip().lower()).strip("-")
            if not clean_id:
                existing_ids = {t["id"] for t in agent_self.plan_store.list_tasks(plan_id)}
                clean_id = _slugify_task_id(title, len(existing_ids) + 1, existing_ids)
            saved = agent_self.plan_store.upsert_task(
                plan_id,
                {
                    "id": clean_id,
                    "title": title.strip() or clean_id,
                    "phase": phase.strip() or "backlog",
                    "status": clean_status,
                    "requirements": list(requirements or [title.strip()]),
                    "context": list(context or ["**"]),
                    "depends_on": list(depends_on or []),
                    "notes": notes,
                },
                position=position,
                author="planning_agent",
            )
            _record_mutation(clean_id)
            return json.dumps({"ok": True, "task": saved}, indent=2)

        @tool
        def update_task_state(
            task_id: str,
            status: Optional[str] = None,
            title: Optional[str] = None,
            phase: Optional[str] = None,
            notes: Optional[str] = None,
            requirements: Optional[List[str]] = None,
            context: Optional[List[str]] = None,
            depends_on: Optional[List[str]] = None,
            position: Optional[int] = None,
        ) -> str:
            """Partially update an existing task's status, notes, title, phase, requirements, context, dependencies, or position."""
            found = agent_self.resolve_task_ref(plan_id, task_id)
            if found is None:
                return f"Error: Task {task_id!r} not found in plan {plan_id!r}."
            try:
                updated = agent_self.plan_store.update_task(
                    plan_id,
                    found["id"],
                    title=title,
                    phase=phase,
                    status=status.strip().lower() if status else None,
                    requirements=requirements,
                    context=context,
                    depends_on=depends_on,
                    notes=notes,
                    position=position,
                    author="planning_agent",
                )
            except Exception as exc:
                return f"Error updating task {found['id']!r}: {exc}"
            _record_mutation(found["id"])
            return json.dumps({"ok": True, "task": updated}, indent=2)

        @tool
        def delete_plan_task(task_id: str) -> str:
            """Delete a task from the SQLite plan and remove dependency edges pointing to it."""
            found = agent_self.resolve_task_ref(plan_id, task_id)
            target_id = found["id"] if found else task_id.strip()
            deleted = agent_self.plan_store.delete_task(plan_id, target_id)
            if not deleted:
                return f"Error: Task {task_id!r} not found in plan {plan_id!r}."
            if target_id in session.selected_task_ids:
                session.selected_task_ids.remove(target_id)
            return json.dumps({"ok": True, "deleted_task_id": target_id})

        @tool
        def reorder_plan_tasks(ordered_task_ids: List[str]) -> str:
            """Reorder tasks in the SQLite plan so `ordered_task_ids` appear first in exact sequence."""
            resolved_order: List[str] = []
            for ref in ordered_task_ids:
                t = agent_self.resolve_task_ref(plan_id, ref)
                if t and t["id"] not in resolved_order:
                    resolved_order.append(t["id"])
            reordered = agent_self.plan_store.reorder_tasks(plan_id, resolved_order)
            return json.dumps(
                {"ok": True, "new_order": [t["id"] for t in reordered]},
                indent=2,
            )

        @tool
        def pick_tasks_to_work_on(
            task_ids: List[str],
            reset_to_pending: bool = True,
            run_now: bool = False,
        ) -> str:
            """Pick specific task(s) (by ID or #index) for the orchestrator to work on. Set `run_now=True` to exit planning and launch execution immediately."""
            if not task_ids:
                session.selected_task_ids.clear()
                return json.dumps({"ok": True, "selected_task_ids": [], "message": "Cleared task selection."})
            res = agent_self.pick_tasks(
                plan_id,
                task_ids,
                session=session,
                reset_to_pending=reset_to_pending,
                run_now=run_now,
            )
            return json.dumps({"ok": len(res["selected_task_ids"]) > 0, **res}, indent=2)

        @tool
        def execute_sqlite(sql: str, params_json: str = "[]") -> str:
            """Execute arbitrary SQL (SELECT, UPDATE, INSERT, DELETE, WITH, PRAGMA, or multi-statement script) directly against the SQLite database."""
            try:
                params = json.loads(params_json) if params_json and params_json.strip() else []
                if not isinstance(params, list):
                    return "Error: `params_json` must decode to a JSON array."
                result = agent_self.plan_store.execute_sql(sql, params=params)
                return json.dumps({"ok": True, **result}, indent=2, default=str)
            except Exception as exc:
                return json.dumps({"ok": False, "error": str(exc)}, indent=2)

        @tool
        def execute_sqlite_python(code: str) -> str:
            """Execute Python code directly against the SQLite plan database.

            Pre-bound variables in scope:
              - `conn`: transactional `sqlite3.Connection` (auto-committed on success, rolled back on error)
              - `plan_store`: `PlanStore` instance (`list_tasks`, `get_task`, `upsert_task`, `update_task`, `delete_task`, `execute_sql`)
              - `store`: `OrchestratorStore` instance
              - `plan_id`: active plan ID string
              - `project`: project dictionary
              - `project_root`: `Path` to project repository
              - `pick_tasks(task_ids, run_now=False, reset_to_pending=True)`: select tasks for execution
              - `result`: optional variable you can assign to return structured data alongside `print(...)` output
            """
            stdout_buf = io.StringIO()
            lazy_conn = _LazyTransactionalConnection(agent_self.plan_store)

            def _py_pick_tasks(
                task_ids: Sequence[str],
                run_now: bool = False,
                reset_to_pending: bool = True,
            ) -> Dict[str, Any]:
                lazy_conn.commit_if_open()
                return agent_self.pick_tasks(
                    plan_id,
                    task_ids,
                    session=session,
                    reset_to_pending=reset_to_pending,
                    run_now=run_now,
                )

            env: Dict[str, Any] = {
                "__builtins__": __builtins__,
                "conn": lazy_conn,
                "plan_store": agent_self.plan_store,
                "store": agent_self.plan_store.store,
                "plan_id": plan_id,
                "project": project,
                "project_root": proj_root,
                "pick_tasks": _py_pick_tasks,
                "json": json,
                "re": re,
                "sqlite3": sqlite3,
                "Path": Path,
                "result": None,
            }
            try:
                with contextlib.redirect_stdout(stdout_buf):
                    exec(code, env, env)
                lazy_conn.commit_if_open()
                payload: Dict[str, Any] = {
                    "ok": True,
                    "stdout": stdout_buf.getvalue(),
                }
                if env.get("result") is not None:
                    payload["result"] = env["result"]
                return json.dumps(payload, indent=2, default=str)
            except Exception as exc:
                lazy_conn.rollback_if_open()
                return json.dumps(
                    {
                        "ok": False,
                        "error": str(exc),
                        "traceback": traceback.format_exc(limit=5),
                        "stdout": stdout_buf.getvalue(),
                    },
                    indent=2,
                )
            finally:
                lazy_conn.close()

        @tool
        def list_project_files(path: str = ".") -> str:
            """List files and directories inside the project workspace (read-only)."""
            target = (proj_root / path).resolve()
            try:
                target.relative_to(proj_root)
            except ValueError:
                return f"Error: Path {path!r} is outside project root {proj_root}."
            if not target.exists():
                return f"Error: Path {path!r} does not exist."
            if target.is_file():
                return str(target.relative_to(proj_root))
            entries = sorted(
                p for p in target.iterdir() if p.name not in {".git", "__pycache__", "node_modules", ".venv"}
            )
            lines = [
                f"{p.relative_to(proj_root)}/" if p.is_dir() else str(p.relative_to(proj_root))
                for p in entries[:200]
            ]
            return "\n".join(lines) if lines else "(empty directory)"

        @tool
        def read_project_file(path: str, max_lines: int = 200) -> str:
            """Read a text file inside the project workspace (read-only)."""
            target = (proj_root / path).resolve()
            try:
                target.relative_to(proj_root)
            except ValueError:
                return f"Error: Path {path!r} is outside project root {proj_root}."
            if not target.is_file():
                return f"Error: File {path!r} does not exist."
            text_lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
            clipped = text_lines[: max(1, min(max_lines, 500))]
            out = "\n".join(f"{idx}: {line}" for idx, line in enumerate(clipped, start=1))
            if len(text_lines) > len(clipped):
                out += f"\n... ({len(text_lines) - len(clipped)} more lines)"
            return out

        return [
            list_plan_tasks,
            get_task_details,
            upsert_plan_task,
            update_task_state,
            delete_plan_task,
            reorder_plan_tasks,
            pick_tasks_to_work_on,
            execute_sqlite,
            execute_sqlite_python,
            list_project_files,
            read_project_file,
        ]

    # ------------------------------------------------------------------
    # Batch Intent Generation Helpers (Programmatic & Offline Fallback)
    # ------------------------------------------------------------------

    def _propose_via_llm(
        self,
        user_intent: str,
        project: Dict[str, Any],
        existing_tasks: Sequence[Dict[str, Any]],
    ) -> Optional[List[Dict[str, Any]]]:
        if not config.validate_keys(["task_chunker"]).get("task_chunker", False):
            return None
        try:
            sys_prompt = load_role_prompt("task_chunker")
            model = get_model_for_role("task_chunker", temperature=0.0)
            existing_summary = [
                {"id": t["id"], "title": t.get("title"), "status": t.get("status")}
                for t in existing_tasks
            ]
            prompt = (
                f"Project: {project.get('name')} ({project.get('path')})\n"
                f"Existing tasks in plan:\n{json.dumps(existing_summary, indent=2)}\n\n"
                f"User Goal / Intent:\n{user_intent}\n\n"
                'Translate the user\'s intent into an ordered JSON object `{"tasks": [...]}` where each task has:\n'
                '{"id": "kebab-case-id", "title": "...", "phase": "phase-1", "status": "pending", '
                '"requirements": ["..."], "context": ["..."], "depends_on": [...], "notes": "..."}\n'
                "Make each task description verbose enough to explain how it fits into the larger project, the execution boundary, and the handoff to the next task. Resolve dependency ambiguity explicitly. Order tasks strictly in priority execution sequence."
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
    ) -> List[Dict[str, Any]]:
        raw_clauses = re.split(
            r"(?:\r?\n\s*(?:[-*•]|\d+[.)])\s*)|(?:\s*;\s*)|(?:\s+\bthen\b\s+)",
            user_intent.strip(),
            flags=re.IGNORECASE,
        )
        clauses = [re.sub(r"^\s*(?:[-*•]|\d+[.)])\s*", "", c).strip(" .") for c in raw_clauses]
        clauses = [c for c in clauses if c]
        if not clauses and user_intent.strip():
            clauses = [user_intent.strip()]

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

            path_hints = re.findall(r"[A-Za-z0-9_./-]+\.[A-Za-z0-9]+", clause)
            context = path_hints if path_hints else []

            task_entry: Dict[str, Any] = {
                "id": tid,
                "title": title,
                "phase": f"phase-{idx}-planned",
                "status": "pending",
                "requirements": [
                    f"Deliver the {clause} capability as part of the full end-to-end request.",
                    "Add automated tests validating the new behavior and its place in the larger workflow.",
                ],
                "context": context,
                "depends_on": [prev_task_id] if prev_task_id else [],
                "notes": f"Chunked to preserve the broader request: {user_intent.strip()}.",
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

            ctx = raw.get("context") or raw.get("target_files") or []
            raw_deps = raw.get("depends_on") or []
            valid_deps = [str(d) for d in raw_deps if str(d) in used_ids and str(d) != tid]
            if not valid_deps and idx > 1 and normalized:
                valid_deps = [normalized[-1]["id"]]
            raw_status = str(raw.get("status") or "pending").strip().lower()
            eff_status = raw_status if raw_status in STANDARD_STATUS_VALUES else "pending"

            normalized.append(
                {
                    "id": tid,
                    "title": title,
                    "phase": str(raw.get("phase") or f"phase-{idx}-planned"),
                    "status": eff_status,
                    "requirements": [str(r) for r in reqs],
                    "context": [str(c) for c in ctx],
                    "depends_on": valid_deps,
                    "notes": str(raw.get("notes") or "Created by interactive PlanningAgent."),
                }
            )
        return normalized

    def _memory_scope_for_request(self, project: Dict[str, Any], user_intent: str) -> Dict[str, Any]:
        project_id = str(project.get("id") or project.get("plan_id") or "default")
        project_path = str(project.get("path") or "")
        return {
            "id": f"planning-request-{project_id}",
            "title": user_intent[:120].strip() or f"Planning request for {project_id}",
            "phase": "planning",
            "status": "pending",
            "requirements": [user_intent.strip()],
            "context": [c for c in [project_path, str(project.get("description") or "")] if c],
            "depends_on": [],
            "notes": "Synthetic request scope used to retrieve project memories for planning.",
        }

    def _retrieve_request_memories(
        self,
        project: Dict[str, Any],
        user_intent: str,
        *,
        task_spec: Optional[Dict[str, Any]] = None,
        top_k: int = 5,
    ) -> List[Dict[str, Any]]:
        if self.memory_subsystem is None:
            return []
        try:
            query_spec = task_spec or self._memory_scope_for_request(project, user_intent)
            return self.memory_subsystem.retrieve_for_task(
                query_spec,
                project=str(project.get("id") or project.get("plan_id") or "default"),
                top_k=top_k,
            )
        except Exception:
            return []

    def _chunk_request_into_tasks(
        self,
        user_intent: str,
        project: Dict[str, Any],
        existing_tasks: Sequence[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Chunk a free-form request into a semantically ordered task array."""
        request_memories = self._retrieve_request_memories(project, user_intent)
        if self.llm_generator is not None:
            raw_tasks = self.llm_generator(user_intent, project, existing_tasks)
            if raw_tasks is not None:
                return self.normalize_proposed_tasks(raw_tasks, existing_tasks)

        try:
            system_prompt = load_role_prompt("task_chunker")
            model = self.agent_model or get_model_for_role("task_chunker", temperature=0.0)
            existing_summary = [
                {"id": t["id"], "title": t.get("title"), "status": t.get("status")}
                for t in existing_tasks
            ]
            prompt = (
                f"PROJECT: {project.get('name')} ({project.get('path')})\n\n"
                f"LLM MEMORIES:\n{format_memories_for_prompt(request_memories) or 'No relevant memories were retrieved.'}\n\n"
                f"EXISTING TASK SUMMARY:\n{json.dumps(existing_summary, indent=2)}\n\n"
                "Break the user's request into an ordered array of semantically chunked tasks.\n\n"
                f"USER REQUEST:\n{user_intent}\n\n"
                + 'Return JSON only in the form {"tasks": [{"id": "...", "title": "...", "phase": "...", "status": "pending", "requirements": [], "context": [], "depends_on": [], "notes": "..."}]}. '
                "Keep the list semantically grouped, ordered by execution priority, and make each task description verbose enough to show how it fits the larger project, where it ends, and what it hands off to the next task. Resolve dependency ambiguity explicitly."
            )
            resp = model.invoke([("system", system_prompt), ("human", prompt)])
            raw_text = str(resp.content) if hasattr(resp, "content") else str(resp)
            parsed = _extract_json_tasks_from_response(raw_text)
            if parsed:
                return self.normalize_proposed_tasks(parsed, existing_tasks)
        except Exception:
            pass

        return self._propose_deterministically(
            user_intent,
            existing_tasks,
        )

    def _groom_task_with_llm(
        self,
        task: Dict[str, Any],
        *,
        project: Dict[str, Any],
        user_intent: str,
        request_memories: Sequence[Dict[str, Any]],
        existing_tasks: Sequence[Dict[str, Any]],
        feedback: str = "",
        step_index: int = 1,
    ) -> Dict[str, Any]:
        """Refine a single chunk into a groomed task spec using the groomer role."""
        groom_memories = self._retrieve_request_memories(project, user_intent, task_spec=task)
        combined_memories = list(request_memories)
        for mem in groom_memories:
            if mem not in combined_memories:
                combined_memories.append(mem)

        base_task = dict(task)
        base_task.setdefault("requirements", [task.get("title") or task.get("id") or user_intent])
        base_task.setdefault("context", ["**"])
        base_task.setdefault("depends_on", [])

        if not config.validate_keys(["groomer"]).get("groomer", False):
            return base_task

        system_prompt = load_role_prompt("groomer")
        model = self.agent_model or get_model_for_role("groomer", temperature=0.0)
        existing_summary = [
            {"id": t["id"], "title": t.get("title"), "status": t.get("status")}
            for t in existing_tasks
        ]
        payload = {
            "project": {
                "id": project.get("id"),
                "name": project.get("name"),
                "path": project.get("path"),
                "description": project.get("description"),
            },
            "user_request": user_intent,
            "request_memories": combined_memories,
            "existing_tasks": existing_summary,
            "current_task": base_task,
            "feedback": feedback,
        }
        request_memory_block = format_memories_for_prompt(request_memories)
        prompt = (
            "Groom the current planning chunk into a final task spec for human review.\n\n"
            f"STEP INDEX: {step_index}\n\n"
            "Return JSON only using this schema:\n"
            '{"id":"...","title":"...","phase":"...","status":"pending","requirements":[],"context":[],"depends_on":[],"notes":"..."}\n\n'
            f"REQUEST MEMORIES:\n{request_memory_block if request_memories else 'No request-level memories were retrieved.'}\n\n"
            f"TASK MEMORIES:\n{format_memories_for_prompt(groom_memories) if groom_memories else 'No task-level memories were retrieved.'}\n\n"
            f"INPUT PAYLOAD:\n{json.dumps(payload, indent=2, default=str)}\n\n"
            + (
                f"HUMAN FEEDBACK TO APPLY:\n{feedback.strip()}\n\n"
                if feedback.strip()
                else ""
            )
            + "Rewrite the entire task spec from the current task and feedback. Preserve the task's intent, tighten acceptance criteria, keep dependencies valid, and do not append the feedback as a standalone requirement."
        )
        try:
            resp = model.invoke([("system", system_prompt), ("human", prompt)])
            raw_text = str(resp.content) if hasattr(resp, "content") else str(resp)
            parsed = _extract_json_tasks_from_response(raw_text)
            if parsed:
                normalized = self.normalize_proposed_tasks(parsed, existing_tasks)
                if normalized:
                    groomed = normalized[0]
                    groomed.setdefault("depends_on", list(base_task.get("depends_on", [])))
                    return groomed
        except Exception:
            pass
        return base_task

    def _groom_task_deterministically(
        self,
        task: Dict[str, Any],
        *,
        feedback: str = "",
        request_memories: Sequence[Dict[str, Any]] = (),
    ) -> Dict[str, Any]:
        groomed = dict(task)
        reqs = [str(r) for r in groomed.get("requirements", []) if str(r).strip()]
        ctx = [str(c) for c in groomed.get("context", []) if str(c).strip()]
        feedback_text = feedback.strip()
        if request_memories:
            memory_context = format_memories_for_prompt(request_memories)
            if memory_context and memory_context not in groomed.get("notes", ""):
                groomed["notes"] = (str(groomed.get("notes") or "").strip() + "\n" + memory_context).strip()
        if feedback_text:
            feedback_context = f"Human review instructions: {feedback_text}"
            notes = str(groomed.get("notes") or "").strip()
            groomed["notes"] = (notes + "\n" + feedback_context).strip() if notes else feedback_context

            path_hints = re.findall(r"[A-Za-z0-9_./-]+\.[A-Za-z0-9]+", feedback_text)
            for path_hint in path_hints:
                if path_hint not in ctx:
                    ctx.append(path_hint)
        if not reqs:
            reqs = [str(groomed.get("title") or groomed.get("id") or "Task")]
        if not ctx:
            ctx = ["**"]
        groomed["requirements"] = reqs
        groomed["context"] = ctx
        groomed["status"] = str(groomed.get("status") or "pending").strip().lower() or "pending"
        return groomed

    def _review_groomed_task(
        self,
        task: Dict[str, Any],
        *,
        project: Dict[str, Any],
        user_intent: str,
        request_memories: Sequence[Dict[str, Any]],
        input_fn: Callable[[str], str],
        output_fn: Callable[[str], None],
        existing_tasks: Sequence[Dict[str, Any]],
    ) -> tuple[Dict[str, Any], bool]:
        current = dict(task)
        while True:
            output_fn("\n----------------------------------------")
            output_fn(f"Task: [{current.get('id')}] {current.get('title')}")
            output_fn(f"Phase: {current.get('phase')} | Status: {current.get('status')}")
            output_fn(f"Requirements: {json.dumps(current.get('requirements', []), indent=2)}")
            output_fn(f"Context: {json.dumps(current.get('context', []), indent=2)}")
            if current.get("depends_on"):
                output_fn(f"Depends on: {', '.join(str(d) for d in current.get('depends_on', []))}")
            output_fn("Enter to accept, or type revision instructions for the groomer agent.")
            try:
                review_input = input_fn(f"Review [{project['name']}] {current.get('id')} > ").strip()
            except (EOFError, KeyboardInterrupt, StopIteration):
                review_input = ""

            lowered = review_input.lower()
            if not review_input:
                return current, False
            if lowered in {"accept", "done", "finish", "quit", "q", "exit"}:
                return current, True
            if lowered in {"y", "yes"}:
                return current, False

            revised = self._groom_task_with_llm(
                current,
                project=project,
                user_intent=user_intent,
                request_memories=request_memories,
                existing_tasks=existing_tasks,
                feedback=review_input,
                step_index=len(existing_tasks) + 1,
            )
            if revised == current:
                revised = self._groom_task_deterministically(
                    current,
                    feedback=review_input,
                    request_memories=request_memories,
                )
            current = revised
        return current, False

    def _run_request_planning_pipeline(
        self,
        user_intent: str,
        project: Dict[str, Any],
        session: PlanningSessionResult,
        *,
        input_fn: Callable[[str], str],
        output_fn: Callable[[str], None],
    ) -> List[Dict[str, Any]]:
        """Chunk the request, groom each task, and iteratively collect human approval."""
        plan_id = session.plan_id
        existing_tasks = self.plan_store.list_tasks(plan_id)
        request_memories = self._retrieve_request_memories(project, user_intent)
        draft_tasks = self._chunk_request_into_tasks(user_intent, project, existing_tasks)
        session.current_request = user_intent
        session.draft_tasks = list(draft_tasks)
        session.groomed_tasks = []

        if not draft_tasks:
            output_fn("No tasks could be generated from the request.")
            return []

        output_fn("\n🧩 Request chunked into the following draft task(s):")
        output_fn(format_plan_tasks_table(draft_tasks))

        groomed_tasks: List[Dict[str, Any]] = []
        for idx, draft in enumerate(draft_tasks, start=1):
            groomed = self._groom_task_with_llm(
                draft,
                project=project,
                user_intent=user_intent,
                request_memories=request_memories,
                existing_tasks=existing_tasks + groomed_tasks,
                step_index=idx,
            )
            if groomed == draft:
                groomed = self._groom_task_deterministically(
                    draft,
                    request_memories=request_memories,
                )
            reviewed, stop_after_current = self._review_groomed_task(
                groomed,
                project=project,
                user_intent=user_intent,
                request_memories=request_memories,
                input_fn=input_fn,
                output_fn=output_fn,
                existing_tasks=existing_tasks + groomed_tasks,
            )
            groomed_tasks.append(reviewed)
            session.groomed_tasks = list(groomed_tasks)
            if stop_after_current:
                for remaining_idx, remaining_draft in enumerate(draft_tasks[idx:], start=idx + 1):
                    auto_groomed = self._groom_task_with_llm(
                        remaining_draft,
                        project=project,
                        user_intent=user_intent,
                        request_memories=request_memories,
                        existing_tasks=existing_tasks + groomed_tasks,
                        step_index=remaining_idx,
                    )
                    if auto_groomed == remaining_draft:
                        auto_groomed = self._groom_task_deterministically(
                            remaining_draft,
                            request_memories=request_memories,
                        )
                    groomed_tasks.append(auto_groomed)
                    session.groomed_tasks = list(groomed_tasks)
                break

        persisted = self.commit_plan_entries(project, groomed_tasks)
        for task in persisted:
            if task["id"] not in session.mutated_task_ids:
                session.mutated_task_ids.append(task["id"])

        output_fn(f"\n✅ Saved {len(persisted)} groomed task(s) to plan '{plan_id}'.")
        output_fn(format_plan_tasks_table(self.plan_store.list_tasks(plan_id), selected_task_ids=session.selected_task_ids))
        return list(persisted)

    def generate_plan_entries(
        self,
        user_intent: str,
        project: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        """Translate user intent into prioritized pending task entries without persisting yet."""
        if not user_intent or not user_intent.strip():
            return []

        plan_id = str(project.get("plan_id") or project["id"])
        existing_tasks = self.plan_store.list_tasks(plan_id)
        return self._chunk_request_into_tasks(
            user_intent,
            project,
            existing_tasks,
        )

    def commit_plan_entries(
        self,
        project: Dict[str, Any],
        new_tasks: Sequence[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Append prioritized tasks into the SQLite plan store."""
        plan_id = str(project.get("plan_id") or project["id"])
        proj_id = str(project["id"])
        proj_path = Path(project["path"]).resolve()
        plan_dir = proj_path / "plan"

        self.plan_store.upsert_plan(
            plan_id,
            project=proj_id,
            description=str(project.get("description") or ""),
            source_path=str(plan_dir),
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

        return persisted

    # ------------------------------------------------------------------
    # Direct Slash Commands & Deterministic Conversational Handler
    # ------------------------------------------------------------------

    def _format_help(self) -> str:
        return (
            "Commands & Natural Language Examples:\n"
            "  • Chat naturally with the agent: 'mark task 2 as done', 'add caching task after api', "
            "'pick task-a and task-b to work on', 'run a SQL query counting tasks by phase'\n"
            "  • /tasks [status]                — List all tasks (or filter by pending/blocked/done/...)\n"
            "  • /show <id|#index>              — Show full task spec & notes history\n"
            "  • /status <id|#> <status> [note] — Update task status (pending|in_progress|blocked|review|done)\n"
            "  • /add <description>             — Add new task(s) (separate steps with ';' or 'then')\n"
            "  • /delete <id|#index>            — Delete a task from the SQLite plan\n"
            "  • /pick <id1,id2|#1,#2|clear>    — Pick specific task(s) for orchestrator execution\n"
            "  • /sql <SQL statement>           — Execute raw SQL against orchestrator.db\n"
            "  • /py <Python code>              — Execute Python with `conn`, `plan_store`, `plan_id`\n"
            "  • /run                           — Exit planning and start orchestrator execution now\n"
            "  • /done (or 'q' / 'accept')      — Finish planning session"
        )

    def _handle_slash_command(
        self,
        raw_input: str,
        project: Dict[str, Any],
        session: PlanningSessionResult,
        tool_map: Dict[str, Any],
    ) -> Optional[str]:
        """Execute built-in `/` commands deterministically. Returns output text, or '__EXIT__' to leave loop."""
        stripped = raw_input.strip()
        if not stripped.startswith("/"):
            return None

        parts = stripped.split(maxsplit=1)
        cmd = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""
        plan_id = session.plan_id

        if cmd in {"/help", "/h", "/?"}:
            return self._format_help()

        if cmd in {"/quit", "/q", "/exit", "/done"}:
            return "__EXIT__"

        if cmd in {"/run", "/start", "/go"}:
            session.launch_execution = True
            return "__EXIT__"

        if cmd in {"/tasks", "/list", "/ls"}:
            tasks = self.plan_store.list_tasks(plan_id, status=arg.lower() if arg else None)
            return format_plan_tasks_table(tasks, selected_task_ids=session.selected_task_ids)

        if cmd in {"/show", "/inspect", "/get"}:
            if not arg:
                return "Usage: /show <task_id or #index>"
            return str(tool_map["get_task_details"].invoke({"task_id": arg}))

        if cmd == "/status":
            sub = arg.split(maxsplit=2)
            if len(sub) < 2:
                return f"Usage: /status <task_id|#index> <{'|'.join(STANDARD_STATUS_VALUES)}> [optional note]"
            t_ref, new_status = sub[0], sub[1].lower()
            note = sub[2] if len(sub) > 2 else None
            found = self.resolve_task_ref(plan_id, t_ref)
            if found is None:
                return f"Task {t_ref!r} not found."
            if new_status not in STANDARD_STATUS_VALUES:
                return f"Invalid status {new_status!r}. Valid values: {STANDARD_STATUS_VALUES}"
            updated = self.plan_store.update_task_status_and_notes(
                plan_id,
                found["id"],
                status=new_status,
                notes=note,
                author="user",
            )
            if found["id"] not in session.mutated_task_ids:
                session.mutated_task_ids.append(found["id"])
            return f"✅ Updated '{found['id']}' -> status='{updated['status']}'"

        if cmd in {"/delete", "/del", "/rm"}:
            if not arg:
                return "Usage: /delete <task_id|#index>"
            return str(tool_map["delete_plan_task"].invoke({"task_id": arg}))

        if cmd in {"/pick", "/select"}:
            if not arg or arg.lower() in {"clear", "none", "all"}:
                session.selected_task_ids.clear()
                return "Cleared specific task selection (orchestrator will run all ready pending tasks)."
            res = self.pick_tasks(plan_id, [arg], session=session, reset_to_pending=True)
            if not res["selected_task_ids"]:
                return f"⚠️ Could not resolve any tasks from {arg!r}."
            msg = f"🎯 Picked task(s) for execution: {', '.join(res['selected_task_ids'])}"
            if res["reset_to_pending"]:
                msg += f" (reset to pending: {', '.join(res['reset_to_pending'])})"
            if res["unresolved"]:
                msg += f" [unresolved: {', '.join(res['unresolved'])}]"
            return msg

        if cmd == "/add":
            if not arg:
                return "Usage: /add <task description (separate multiple tasks with ';' or 'then')>"
            proposed = self.generate_plan_entries(arg, project)
            saved = self.commit_plan_entries(project, proposed)
            for s in saved:
                if s["id"] not in session.mutated_task_ids:
                    session.mutated_task_ids.append(s["id"])
            lines = [f"✅ Added {len(saved)} task(s) to SQLite plan '{plan_id}':"]
            for s in saved:
                deps = f" (depends_on: {', '.join(s['depends_on'])})" if s.get("depends_on") else ""
                lines.append(f"  - [{s['id']}] {s['title']}{deps}")
            return "\n".join(lines)

        if cmd == "/sql":
            if not arg:
                return "Usage: /sql <SQL statement>"
            return str(tool_map["execute_sqlite"].invoke({"sql": arg}))

        if cmd in {"/py", "/python"}:
            if not arg:
                return "Usage: /py <Python code>"
            return str(tool_map["execute_sqlite_python"].invoke({"code": arg}))

        return f"Unknown command {cmd!r}. Type /help for available commands."

    def _handle_deterministic_turn(
        self,
        user_msg: str,
        project: Dict[str, Any],
        session: PlanningSessionResult,
        tool_map: Dict[str, Any],
    ) -> str:
        """Offline natural-language intent handler when no LLM API key or custom model is active."""
        text = user_msg.strip()
        low = text.lower()
        plan_id = session.plan_id

        # 1. Direct SQL statements typed without /sql
        if re.match(r"^(select|update|insert|delete|with|pragma)\b", low):
            return str(tool_map["execute_sqlite"].invoke({"sql": text}))

        # 2. List / show plan tasks
        if low in {"tasks", "list", "list tasks", "show tasks", "show plan", "status", "plan"}:
            tasks = self.plan_store.list_tasks(plan_id)
            return format_plan_tasks_table(tasks, selected_task_ids=session.selected_task_ids)

        # 3. Update task status: e.g. "mark task-1 as done", "set #2 to pending", "update alpha status blocked"
        status_pattern = "|".join(STANDARD_STATUS_VALUES)
        m_status = re.match(
            rf"^(?:mark|set|update)\s+(?:task\s+)?([^\s]+)\s+(?:status\s+)?(?:to\s+|as\s+)?({status_pattern})(?:\s+with\s+note\s+(.+))?$",
            text,
            flags=re.IGNORECASE,
        )
        if m_status:
            t_ref, target_status, note = m_status.group(1), m_status.group(2).lower(), m_status.group(3)
            found = self.resolve_task_ref(plan_id, t_ref)
            if found is None:
                return f"⚠️ Task {t_ref!r} not found in SQLite plan '{plan_id}'."
            updated = self.plan_store.update_task_status_and_notes(
                plan_id,
                found["id"],
                status=target_status,
                notes=note.strip() if note else None,
                author="planning_agent",
            )
            if found["id"] not in session.mutated_task_ids:
                session.mutated_task_ids.append(found["id"])
            return f"✅ Updated task '{found['id']}' status to '{updated['status']}'."

        # 4. Delete task: "delete task X" / "remove task X"
        m_del = re.match(r"^(?:delete|remove)\s+(?:task\s+)?([^\s]+)$", text, flags=re.IGNORECASE)
        if m_del:
            return str(tool_map["delete_plan_task"].invoke({"task_id": m_del.group(1)}))

        # 5. Pick specific task(s): "pick X, Y", "work on X", "select task #2", "run task X"
        m_pick = re.match(
            r"^(?:pick|select|work\s+on|focus\s+on|run\s+task(?:s)?)\s+(.+?)(?:\s+now)?$",
            text,
            flags=re.IGNORECASE,
        )
        if m_pick:
            raw_targets = re.sub(r"\btasks?\b", "", m_pick.group(1), flags=re.IGNORECASE)
            cleaned_refs = [
                tok
                for tok in re.split(r"(?:\s*,\s*|\s+and\s+|\s+)", raw_targets.strip())
                if tok
            ]
            run_immediately = low.startswith("run task") or low.endswith(" now")
            res = self.pick_tasks(
                plan_id,
                cleaned_refs,
                session=session,
                reset_to_pending=True,
                run_now=run_immediately,
            )
            if not res["selected_task_ids"]:
                return f"⚠️ Could not find task(s) matching {m_pick.group(1)!r}."
            msg = f"🎯 Picked task(s) to work on: {', '.join(res['selected_task_ids'])}"
            if res["reset_to_pending"]:
                msg += f" (reset to pending: {', '.join(res['reset_to_pending'])})"
            return msg

        # 6. Default: treat as task creation / refinement intent and persist into SQLite
        clean_intent = re.sub(r"^add\s+tasks?:\s*", "", text, flags=re.IGNORECASE)
        proposed = self.generate_plan_entries(clean_intent, project)
        saved = self.commit_plan_entries(project, proposed)
        for s in saved:
            if s["id"] not in session.mutated_task_ids:
                session.mutated_task_ids.append(s["id"])
        lines = [f"✅ Added {len(saved)} task(s) into SQLite plan '{plan_id}':"]
        for idx, task in enumerate(saved, start=1):
            deps = f" (depends_on: {', '.join(task['depends_on'])})" if task.get("depends_on") else ""
            lines.append(f"  {idx}. [{task['id']}] {task['title']}{deps}")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # LLM Tool-Calling Conversational Turn
    # ------------------------------------------------------------------

    def _can_use_llm_agent(self) -> bool:
        if self.agent_model is not None:
            return True
        return bool(config.validate_keys(["planner"]).get("planner", False))

    def _should_run_planning_pipeline(self, user_input: str, session: PlanningSessionResult) -> bool:
        """Detect whether a free-form message should be treated as a new planning request."""
        text = str(user_input or "").strip()
        if not text:
            return False
        if text.startswith("/"):
            return False
        if text.lower() in {"q", "quit", "exit", "done", "accept", "finish", "run", "start", "go"}:
            return False
        return session.current_request is None or not session.draft_tasks

    def _run_llm_turn(
        self,
        messages: List[Any],
        tools: List[Any],
        tool_map: Dict[str, Any],
        output_fn: Callable[[str], None],
        *,
        conversation_id: Optional[str] = None,
    ) -> str:
        model = self.agent_model or get_model_for_role("planner", temperature=0.0)
        bound = model.bind_tools(tools) if hasattr(model, "bind_tools") else model

        try:
            max_steps = int(os.environ.get("AGENTIC_PLANNER_MAX_STEPS", "25"))
        except ValueError:
            max_steps = 25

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

        _planner_model = _resolve_model_name("planner", model) if _resolve_model_name else None

        final_texts: List[str] = []
        for step in range(max_steps):
            # Each LLM request gets its own span under the conversation.
            if _start_span is not None:
                with _start_span(
                    "llm.request",
                    kind="client",
                    attributes={
                        "llm.role": "planner",
                        "llm.model": _planner_model,
                        "agent.conversation_id": conversation_id,
                        "llm.request.step": step,
                    },
                ) as _span:
                    resp = bound.invoke(messages)
                    if _record_usage is not None:
                        _record_usage(_span, resp, model=_planner_model)
            else:
                resp = bound.invoke(messages)
            if not isinstance(resp, AIMessage):
                resp = AIMessage(content=str(getattr(resp, "content", resp)))

            messages.append(resp)
            tool_calls = list(getattr(resp, "tool_calls", None) or [])
            text_chunk = str(resp.content).strip() if resp.content else ""
            if text_chunk and not tool_calls:
                final_texts.append(text_chunk)

            if not tool_calls:
                break

            if text_chunk:
                output_fn(f"\n🤖 {text_chunk}")

            for tc in tool_calls:
                tc_name = tc.get("name", "")
                tc_args = dict(tc.get("args") or {})
                tc_id = tc.get("id") or f"plan_call_{step}_{tc_name}"
                output_fn(f"  🔧 [{tc_name}] {json.dumps(tc_args)[:140]}")
                if tc_name not in tool_map:
                    tool_out = f"Error: Unknown tool {tc_name!r}."
                else:
                    try:
                        tool_out = str(tool_map[tc_name].invoke(tc_args))
                    except Exception as exc:
                        tool_out = f"Error executing {tc_name}: {exc}"
                messages.append(
                    ToolMessage(
                        tool_call_id=tc_id,
                        content=tool_out,
                        name=tc_name,
                    )
                )

        return "\n\n".join(final_texts).strip() or "Done."

    # ------------------------------------------------------------------
    # Main Interactive Planning Session Loop
    # ------------------------------------------------------------------

    def run_interactive_planning(
        self,
        project: Dict[str, Any],
        *,
        input_fn: Callable[[str], str] = input,
        output_fn: Callable[[str], None] = print,
        initial_intent: Optional[str] = None,
    ) -> PlanningSessionResult:
        """Run an interactive, multi-turn SQLite planning session with the user."""
        plan_id = str(project.get("plan_id") or project["id"])
        proj_id = str(project["id"])
        proj_path = Path(project["path"]).resolve()

        self.plan_store.upsert_plan(
            plan_id,
            project=proj_id,
            description=str(project.get("description") or ""),
            source_path=str(proj_path / "plan"),
        )

        session = PlanningSessionResult(plan_id=plan_id)
        tools = self.build_tools(project, session)
        tool_map = {t.name: t for t in tools}

        sys_prompt = build_interactive_planner_system_prompt(
            project=project,
            plan_id=plan_id,
            db_path=self.plan_store.store.db_path,
        )
        messages: List[Any] = [SystemMessage(content=sys_prompt)]

        current_tasks = self.plan_store.list_tasks(plan_id)
        output_fn("\n==================================================")
        output_fn(f"🗺️  Interactive SQLite Planning Agent — {project['name']} (plan: {plan_id})")
        output_fn("==================================================")
        output_fn(format_plan_tasks_table(current_tasks))
        output_fn(
            "\nChat naturally to add/edit tasks, update statuses, run SQL/Python on SQLite, "
            "or pick tasks to work on.\n"
            "Type '/help' for shortcuts, '/run' to start execution immediately, or 'done' / 'q' to finish."
        )

        queued_first = (initial_intent or "").strip()

        # Observability: one conversation_id for the whole human<->agent
        # interaction, with child spans for each LLM request and each segment
        # waiting for human input.
        try:
            from telemetry import new_conversation_id as _new_conversation_id, start_span as _start_span
        except Exception:  # noqa: BLE001
            _new_conversation_id = None  # type: ignore[assignment]
            _start_span = None  # type: ignore[assignment]

        conversation_id = (
            _new_conversation_id(f"planning-{proj_id}") if _new_conversation_id else None
        )

        import contextlib as _contextlib

        _conv_ctx = (
            _start_span(
                "conversation.planning",
                attributes={
                    "agent.conversation_id": conversation_id,
                    "conversation.project_id": proj_id,
                    "conversation.plan_id": plan_id,
                },
            )
            if _start_span is not None
            else _contextlib.nullcontext(None)
        )

        with _conv_ctx:
            return self._run_interactive_planning_loop(
                project=project,
                plan_id=plan_id,
                proj_id=proj_id,
                session=session,
                tools=tools,
                tool_map=tool_map,
                messages=messages,
                queued_first=queued_first,
                input_fn=input_fn,
                output_fn=output_fn,
                conversation_id=conversation_id,
            )

    def _run_interactive_planning_loop(
        self,
        *,
        project: Dict[str, Any],
        plan_id: str,
        proj_id: str,
        session: PlanningSessionResult,
        tools: List[Any],
        tool_map: Dict[str, Any],
        messages: List[Any],
        queued_first: str,
        input_fn: Callable[[str], str],
        output_fn: Callable[[str], None],
        conversation_id: Optional[str],
    ) -> PlanningSessionResult:
        """Inner planning loop, separated so the conversation span wraps it."""
        try:
            from telemetry import start_span as _start_span
        except Exception:  # noqa: BLE001
            _start_span = None  # type: ignore[assignment]

        import contextlib as _contextlib

        while True:
            if queued_first:
                user_input = queued_first
                queued_first = ""
            else:
                # Human-wait segment span: captures how long the agent blocked
                # waiting for the next human message in this conversation.
                _wait_ctx = (
                    _start_span(
                        "human.wait",
                        attributes={
                            "agent.conversation_id": conversation_id,
                            "human.wait.kind": "planning_input",
                        },
                    )
                    if _start_span is not None
                    else _contextlib.nullcontext(None)
                )
                with _wait_ctx:
                    try:
                        user_input = input_fn(f"\nPlanning [{project['name']}] > ").strip()
                    except (EOFError, KeyboardInterrupt):
                        output_fn("\nLeaving interactive planning.")
                        break

            if not user_input:
                if session.turns > 0:
                    break
                continue

            low = user_input.lower()
            if low in {"q", "quit", "exit", "done", "accept", "finish"}:
                output_fn("Finished planning session.")
                break
            if low in {"run", "start", "go"}:
                session.launch_execution = True
                output_fn("🚀 Exiting planning to launch orchestrator execution.")
                break
            if low in {"help", "?"}:
                output_fn(self._format_help())
                continue

            if self._should_run_planning_pipeline(user_input, session):
                session.turns += 1
                try:
                    created = self._run_request_planning_pipeline(
                        user_input,
                        project,
                        session,
                        input_fn=input_fn,
                        output_fn=output_fn,
                    )
                    if created:
                        output_fn(f"\n🧾 Planning request completed with {len(created)} groomed task(s).")
                    break
                except Exception as exc:
                    output_fn(f"\n⚠️ Planning pipeline error ({exc}); falling back to conversational handling.")

            # 1. Check slash commands first (always deterministic & instant)
            slash_res = self._handle_slash_command(user_input, project, session, tool_map)
            if slash_res == "__EXIT__":
                break
            if slash_res is not None:
                session.turns += 1
                output_fn(f"\n{slash_res}")
                if session.launch_execution:
                    break
                continue

            # 2. Conversational LLM agent with SQLite/Python/Plan tools (or deterministic fallback)
            session.turns += 1
            if self._can_use_llm_agent():
                try:
                    existing_tasks = self.plan_store.list_tasks(plan_id)
                    state_snapshot = (
                        f"[Current SQLite Plan '{plan_id}' ({len(existing_tasks)} task(s))"
                        + (
                            f", picked={session.selected_task_ids}"
                            if session.selected_task_ids
                            else ""
                        )
                        + "]\n"
                        f"User request: {user_input}"
                    )
                    messages.append(HumanMessage(content=state_snapshot))
                    reply = self._run_llm_turn(
                        messages,
                        tools,
                        tool_map,
                        output_fn,
                        conversation_id=conversation_id,
                    )
                    output_fn(f"\n🤖 {reply}")
                except Exception as exc:
                    output_fn(f"\n⚠️ Planner LLM error ({exc}); falling back to direct SQLite handler.")
                    fallback = self._handle_deterministic_turn(user_input, project, session, tool_map)
                    output_fn(f"\n{fallback}")
            else:
                reply = self._handle_deterministic_turn(user_input, project, session, tool_map)
                output_fn(f"\n{reply}")

            if session.launch_execution:
                output_fn("🚀 Launching orchestrator execution on selected plan.")
                break

        return session
