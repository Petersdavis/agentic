"""Role-specific tool sets for agents invoked through ``exec_agent``.

Each role's tools are chosen to match the capabilities described in its
``src/roles/<role>.agents.md`` file. Storage-backed tools wrap the existing
layer-2 functions in :mod:`tools.task_tools` and :mod:`tools.memory_tools`
with an injected store so roles can persist plans, tasks, and memories.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from langchain_core.tools import BaseTool, tool

from embedding_client import EmbeddingCallable, default_embedder
from storage.memory_store import MemoryStore
from storage.sqlite import SqliteStore, bootstrap_store
from storage.task_store import PlanStore
from runtime.project_context import get_env_project_context
from tools import memory_tools, task_tools
from tools.bash_tools import execute_command
from tools.docker_tools import docker_exec
from tools.file_tools import build_file_tools
from tools.cli_tools import DEFAULT_AGENT_ROLES, DEFAULT_PIPELINES
from tools.git_tools import (
    git_commit,
    git_delete_branch,
    git_diff,
    git_merge,
    git_remove_worktree,
    git_status,
)
from tools.master_tools import build_master_tools
from tools.todo_tools import todo_write

REPO_ROOT = Path(__file__).resolve().parents[2]

#: Roles whose agents.md files explicitly forbid tool use or file access.
_NO_TOOL_ROLES = frozenset({"task_chunker", "task_groomer", "file_summary"})

#: Repository ingestion deletes every file and folder memory and rebuilds them,
#: so it stays a human-owned, master-only action. The orchestrator must never
#: reach it: an ingestion triggered from inside a task loop would destroy the
#: memories the workers are summarising against.
_ORCHESTRATOR_EXCLUDED_PIPELINES = frozenset({"repo_ingestion"})
_ORCHESTRATOR_EXCLUDED_ROLES = frozenset({"repo_ingestion"})


def _json(payload: Any) -> str:
    return json.dumps(payload, default=str)


def _embedding_text(content: str) -> str:
    """Build embedding text from JSON leaf values only (no keys or punctuation)."""
    try:
        parsed = json.loads(content)
    except (TypeError, ValueError):
        return str(content or "").strip()

    lines: List[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)
        elif isinstance(node, (str, int, float, bool)):
            text = str(node).strip()
            if text:
                lines.append(text)

    walk(parsed)
    return "\n".join(lines).strip()


def _build_task_tools(
    store: SqliteStore, plan_id: Optional[str] = None
) -> Dict[str, BaseTool]:
    """Build the task tools, pre-binding ``plan_id`` when one is known (ADR 0003).

    Every plan-scoped tool accepts an OPTIONAL ``plan_id`` argument whose
    explicit value wins over the bound one (for cross-plan calls); when neither
    is available the call is delegated unchanged to :mod:`tools.task_tools`,
    which reports a structured ``{"ok": false, ...}`` error through
    ``_require_plan_id``/``_plan_error``. Parameters are ordered so required
    arguments come first and every parameter after the optional ``plan_id`` has
    a default, because LangChain derives the tool schema from the signature;
    tools are invoked by keyword dictionaries.
    """
    plans = PlanStore(store)
    bound_plan_id = str(plan_id or "").strip() or None

    def _resolve_plan_id(explicit: Optional[str]) -> Optional[str]:
        text = str(explicit or "").strip()
        return text or bound_plan_id

    @tool("get_plan")
    def get_plan(plan_id: Optional[str] = None) -> str:
        """Fetch a plan with its ordered tasks."""
        return _json(task_tools.get_plan(plans, _resolve_plan_id(plan_id)))

    @tool("list_plans")
    def list_plans(project: Optional[str] = None) -> str:
        """List plans, optionally filtered by project."""
        return _json(task_tools.list_plans(plans, project))

    @tool("upsert_plan")
    def upsert_plan(
        plan_id: Optional[str] = None,
        project: Optional[str] = None,
        title: str = "",
        description: str = "",
    ) -> str:
        """Create or update a plan record."""
        fields: Dict[str, Any] = {"title": title, "description": description}
        if project is not None:
            fields["project"] = project
        return _json(task_tools.upsert_plan(plans, _resolve_plan_id(plan_id), **fields))

    @tool("upsert_tasks")
    def upsert_tasks(
        tasks: List[Dict[str, Any]],
        plan_id: Optional[str] = None,
        author: str = "task_manager",
    ) -> str:
        """Replace a plan's full ordered task list atomically."""
        return _json(
            task_tools.upsert_tasks(
                plans, _resolve_plan_id(plan_id), tasks, author=author
            )
        )

    @tool("update_task")
    def update_task(
        task_ref: str,
        plan_id: Optional[str] = None,
        title: Optional[str] = None,
        phase: Optional[str] = None,
        status: Optional[str] = None,
        requirements: Optional[List[str]] = None,
        context: Optional[List[str]] = None,
        depends_on: Optional[List[str]] = None,
        notes: Optional[str] = None,
        position: Optional[int] = None,
    ) -> str:
        """Partially update a task's fields."""
        fields = {
            key: value
            for key, value in {
                "title": title,
                "phase": phase,
                "status": status,
                "requirements": requirements,
                "context": context,
                "depends_on": depends_on,
                "notes": notes,
                "position": position,
            }.items()
            if value is not None
        }
        return _json(
            task_tools.update_task(
                plans, _resolve_plan_id(plan_id), task_ref, **fields
            )
        )

    @tool("set_task_status")
    def set_task_status(
        task_ref: str,
        plan_id: Optional[str] = None,
        status: Optional[str] = None,
        notes: Optional[str] = None,
    ) -> str:
        """Update task status and/or notes with note history."""
        return _json(
            task_tools.set_task_status(
                plans,
                _resolve_plan_id(plan_id),
                task_ref,
                status=status,
                notes=notes,
            )
        )

    @tool("delete_task")
    def delete_task(task_ref: str, plan_id: Optional[str] = None) -> str:
        """Delete a task and compact remaining positions."""
        return _json(
            task_tools.delete_task(plans, _resolve_plan_id(plan_id), task_ref)
        )

    @tool("pending_tasks")
    def pending_tasks(
        plan_id: Optional[str] = None, ready_only: bool = False
    ) -> str:
        """Return pending tasks annotated with readiness."""
        return _json(
            task_tools.pending_tasks(
                plans, _resolve_plan_id(plan_id), ready_only=ready_only
            )
        )

    @tool("validate_plan")
    def validate_plan(plan_id: Optional[str] = None) -> str:
        """Validate plan ordering, ids, and dependency integrity."""
        return _json(task_tools.validate(plans, _resolve_plan_id(plan_id)))

    @tool("execute_sql")
    def execute_sql(sql: str, params: Optional[List[Any]] = None) -> str:
        """Execute ad-hoc SQLite SQL for explicit debugging or repair."""
        return _json(task_tools.execute_sql(plans, sql, params))

    built = [
        get_plan,
        list_plans,
        upsert_plan,
        upsert_tasks,
        update_task,
        set_task_status,
        delete_task,
        pending_tasks,
        validate_plan,
        execute_sql,
    ]
    return {item.name: item for item in built}


def _build_memory_tools(
    store: SqliteStore,
    embedder: Optional[EmbeddingCallable] = None,
) -> Dict[str, BaseTool]:
    memories = MemoryStore(store)
    plans = PlanStore(store)
    embedder_fn = embedder or default_embedder()

    def _embed(content: str) -> Optional[List[float]]:
        text = _embedding_text(content)
        if not text:
            return None
        try:
            vector = embedder_fn(text)
        except Exception:  # noqa: BLE001 - embeddings must never fail persistence
            return None
        if not vector:
            return None
        return [float(value) for value in vector]

    @tool("create_memory")
    def create_memory(
        content: str,
        project: str = "default",
        memory_type: str = "general",
        category: str = "discovery",
        summary: str = "",
        tags: Optional[List[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        reason: str = "Initial memory creation",
        embed: bool = True,
    ) -> str:
        """Create a memory record; structured JSON content is embedded by leaf values."""
        embedding = _embed(content) if embed else None
        return _json(
            memory_tools.create_memory(
                memories,
                content,
                project=project,
                memory_type=memory_type,
                category=category,
                summary=summary,
                tags=tags,
                metadata=metadata,
                embedding=embedding,
                reason=reason,
                actor="memory_manager",
            )
        )

    @tool("update_memory")
    def update_memory(
        memory_id: str,
        content: Optional[str] = None,
        summary: Optional[str] = None,
        memory_type: Optional[str] = None,
        category: Optional[str] = None,
        tags: Optional[List[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        status: Optional[str] = None,
        reason: str = "",
        embed: bool = True,
    ) -> str:
        """Update a memory; new content is re-embedded when ``embed`` is true."""
        fields: Dict[str, Any] = {
            key: value
            for key, value in {
                "content": content,
                "summary": summary,
                "memory_type": memory_type,
                "category": category,
                "tags": tags,
                "metadata": metadata,
                "status": status,
                "reason": reason,
            }.items()
            if value is not None
        }
        if content is not None and embed:
            embedding = _embed(content)
            if embedding is not None:
                fields["embedding"] = embedding
        return _json(memory_tools.update_memory(memories, memory_id, **fields))

    @tool("query_memory")
    def query_memory(
        project: Optional[str] = None,
        memory_type: Optional[str] = None,
        category: Optional[str] = None,
        search: Optional[str] = None,
        include_stale: bool = False,
        limit: int = 50,
    ) -> str:
        """List or search memories, preferring active (non-stale) records."""
        return _json(
            memory_tools.query_memory(
                memories,
                project=project,
                memory_type=memory_type,
                category=category,
                search=search,
                include_stale=include_stale,
                limit=limit,
            )
        )

    @tool("delete_memories_by_type")
    def delete_memories_by_type(
        project: Optional[str] = None,
        memory_types: Optional[List[str]] = None,
    ) -> str:
        """Delete all memories of the given types for a project."""
        return _json(
            memory_tools.delete_memories_by_type(
                memories,
                project=project,
                memory_types=memory_types or ["file", "folder"],
            )
        )

    @tool("inspect_provenance")
    def inspect_provenance(memory_id: str, include_lineage: bool = True) -> str:
        """Return provenance (and optionally lineage) for a memory."""
        return _json(
            memory_tools.inspect_provenance(
                memories, memory_id, include_lineage=include_lineage
            )
        )

    @tool("memory_summary_by_type")
    def memory_summary_by_type(
        project: Optional[str] = None,
        include_stale: bool = False,
    ) -> str:
        """Summarize memory counts grouped by memory type."""
        return _json(
            memory_tools.memory_summary_by_type(
                memories, project=project, include_stale=include_stale
            )
        )

    @tool("execute_sql")
    def execute_sql(sql: str, params: Optional[List[Any]] = None) -> str:
        """Execute ad-hoc SQLite SQL against the memory store for inspection/repair."""
        return _json(task_tools.execute_sql(plans, sql, params))

    built = [
        create_memory,
        update_memory,
        query_memory,
        delete_memories_by_type,
        inspect_provenance,
        memory_summary_by_type,
        execute_sql,
    ]
    return {item.name: item for item in built}


def resolve_role_tools(
    role: str,
    *,
    store: Optional[SqliteStore] = None,
    root: Optional[Path] = None,
    embedder: Optional[EmbeddingCallable] = None,
    plan_id: Optional[str] = None,
) -> List[BaseTool]:
    """Return the tool set matching ``src/roles/<role>.agents.md``.

    Roles whose role prompt forbids tool use return an empty list. Roles that
    mutate plans or memories receive storage-backed tools bound to ``store`` (or
    the default SQLite store when omitted).

    Plan-scoped task tools pre-bind ``plan_id`` at construction time (ADR 0003):
    the explicit ``plan_id`` argument wins, otherwise ``AGENTIC_PLAN_ID`` from
    the process environment is read through
    :func:`runtime.project_context.get_env_project_context`. When both are
    unset the tools stay unbound and each call needs an explicit ``plan_id``.
    """
    key = str(role or "").strip().lower()
    if key.endswith(".agents.md"):
        key = key[: -len(".agents.md")]
    resolved_root = Path(root or REPO_ROOT).resolve()

    if not key or key in _NO_TOOL_ROLES:
        return []
    if key == "master":
        return build_master_tools(root=resolved_root)
    if key == "orchestrator":
        # The orchestrator delegates implementation through the worker role,
        # which is the only worker entrypoint that binds a tool set.
        # repo_ingestion is deliberately absent from both allowlists: it stays
        # a human-triggered master action (see _ORCHESTRATOR_EXCLUDED_*).
        return build_master_tools(
            root=resolved_root,
            pipelines=tuple(
                name
                for name in DEFAULT_PIPELINES
                if name not in _ORCHESTRATOR_EXCLUDED_PIPELINES
            ),
            roles=(
                *(
                    name
                    for name in DEFAULT_AGENT_ROLES
                    if name not in _ORCHESTRATOR_EXCLUDED_ROLES
                ),
                "worker",
            ),
        )

    resolved_store = store or bootstrap_store(repo_root=resolved_root)
    bound_plan_id = str(plan_id or "").strip() or None
    if bound_plan_id is None:
        env_context = get_env_project_context()
        if env_context is not None:
            bound_plan_id = env_context.plan_id
    file_tools = build_file_tools(root=resolved_root)
    read_only_files = [item for item in file_tools if item.name != "write_file"]

    if key == "task_manager":
        return [
            *_build_task_tools(resolved_store, plan_id=bound_plan_id).values(),
            *read_only_files,
        ]
    if key == "memory_manager":
        return [
            *_build_memory_tools(resolved_store, embedder).values(),
            *read_only_files,
        ]
    if key == "worker":
        memory_tools_map = _build_memory_tools(resolved_store, embedder)
        return [
            *file_tools,
            git_status,
            git_diff,
            git_commit,
            execute_command,
            docker_exec,
            memory_tools_map["create_memory"],
            memory_tools_map["query_memory"],
            todo_write,
        ]
    if key == "reviewer":
        task_tools_map = _build_task_tools(resolved_store, plan_id=bound_plan_id)
        memory_tools_map = _build_memory_tools(resolved_store, embedder)
        return [
            *read_only_files,
            git_status,
            git_diff,
            execute_command,
            memory_tools_map["create_memory"],
            task_tools_map["update_task"],
            task_tools_map["set_task_status"],
        ]
    if key == "merge":
        return [
            git_status,
            git_diff,
            git_merge,
            git_remove_worktree,
            git_delete_branch,
            execute_command,
        ]
    if key == "repo_ingestion":
        memory_tools_map = _build_memory_tools(resolved_store, embedder)
        return [
            *read_only_files,
            memory_tools_map["create_memory"],
            memory_tools_map["update_memory"],
            memory_tools_map["query_memory"],
            memory_tools_map["memory_summary_by_type"],
        ]
    if key == "task_expounder":
        return [_build_memory_tools(resolved_store, embedder)["query_memory"]]

    return []
