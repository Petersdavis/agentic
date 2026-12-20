"""Task grooming LangGraph pipeline.

Entrypoint::

    pdm run src/pipelines/task_groomer.py --project <project_id> <<'EOF'
    <project or feature description>
    EOF

Graph stages:

1. ``expound`` — expand the incoming prompt into a structured senior-level brief.
2. ``chunk`` — split the brief into ordered, explicitly linked work chunks.
3. ``groom`` — fan out each chunk to an independent grooming node that enriches
   it into a worker-ready task. At most five chunks groom concurrently, and
   each groomed task is committed to the task manager in ``review`` status as
   soon as it returns.

Generic CLI parsing, stdin/stdout handling, model resolution, and JSON helpers
live in [`base.py`](src/pipelines/base.py:1). This module owns only the graph
and its node-specific logic.

Convention: prefer private member/helper functions (leading underscore) unless
a symbol genuinely needs to be exposed; keep the exported API surface area
minimal and refactor shared logic into a dedicated helper rather than widening
the public API.
"""

from __future__ import annotations

import json
import operator
import sys
import time
from pathlib import Path
from typing import (
    Annotated,
    Any,
    Callable,
    Dict,
    List,
    Optional,
    Sequence,
    TypedDict,
)

_SRC_DIR = Path(__file__).resolve().parent.parent
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from langchain_core.messages import HumanMessage, SystemMessage  # noqa: E402
from langgraph.graph import END, START, StateGraph  # noqa: E402
from langgraph.types import Send  # noqa: E402

from model_factory import (  # noqa: E402
    MEMORY_MANAGER_MODEL_CONFIG,
    TASK_GROOMER_MODEL_CONFIG,
    ModelBacked,
    ModelFactory,
)
from pipelines.base import (  # noqa: E402  (re-exported helpers)
    ensure_list,
    error_result,
    load_role_prompt,
    message_text,
    ok_result,
    parse_json_response,
    prefer,
    run_pipeline_cli,
    unique_strings,
)
from storage.projects import ProjectRepository  # noqa: E402
from storage.sqlite import SqliteStore, bootstrap_store  # noqa: E402
from storage.task_store import PlanStore  # noqa: E402

PIPELINE_NAME = "task_groomer"
PIPELINE_DESCRIPTION = (
    "Task grooming pipeline: prompt on stdin -> worker-ready task JSON"
)
PIPELINE_MODEL_CONFIG = TASK_GROOMER_MODEL_CONFIG
PIPELINE_MODEL_FACTORY = ModelFactory(TASK_GROOMER_MODEL_CONFIG)
PROVIDER_ENV = PIPELINE_MODEL_CONFIG.provider_env
MODEL_ENV = PIPELINE_MODEL_CONFIG.model_env

EXPOUND_ROLE_FILE = "task_expounder.agents.md"
CHUNK_ROLE_FILE = "task_chunker.agents.md"
GROOM_ROLE_FILE = "task_groomer.agents.md"
MEMORY_MANAGER_ROLE_FILE = "memory_manager.agents.md"

MEMORY_MANAGER_MODEL_FACTORY = ModelFactory(MEMORY_MANAGER_MODEL_CONFIG)

MemoryProvider = Callable[[str, str, Sequence[str]], List[dict]]
ExistingTasksProvider = Callable[[str], List[dict]]

_MEMORY_CONTENT_LIMIT = 400
_CHUNK_MAX_ATTEMPTS = 3
DEFAULT_GROOM_CONCURRENCY = 5
REVIEW_TASK_STATUS = "review"


class GroomerState(TypedDict, total=False):
    """State passed between task grooming graph nodes."""

    project: str
    plan_id: str
    prompt: str
    memories: List[dict]
    compact_memories: List[dict]
    existing_tasks: List[dict]
    brief: Dict[str, Any]
    chunks: List[dict]
    chunk: Dict[str, Any]
    label_map: Dict[str, str]
    tasks: Annotated[List[dict], operator.add]
    errors: Annotated[List[str], operator.add]


# ----------------------------------------------------------------------
# Link merging
# ----------------------------------------------------------------------


def _link_key(item: Any, kind: str) -> tuple:
    if not isinstance(item, dict):
        return ("raw", str(item))
    if kind == "inputs":
        return (
            "in",
            str(item.get("from_task") or ""),
            str(item.get("artifact") or ""),
            str(item.get("location") or ""),
        )
    return (
        "out",
        str(item.get("artifact") or ""),
        str(item.get("location") or ""),
    )


def _merge_links(chunk_items: Any, groomed_items: Any, kind: str) -> List[Any]:
    """Merge chunk and groomed link records, preferring refined groomed entries.

    Chunk-provided inputs/outputs are never dropped, so cross-task linkage
    survives even if the grooming model omits it.
    """
    result: List[Any] = []
    seen = set()
    for item in list(ensure_list(groomed_items)) + list(ensure_list(chunk_items)):
        key = _link_key(item, kind)
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result


# ----------------------------------------------------------------------
# Memory and context formatting
# ----------------------------------------------------------------------


def _safe_load_memories(
    provider: Optional[MemoryProvider],
    project: str,
    query: str,
    kinds: Sequence[str],
) -> List[dict]:
    if provider is None:
        return []
    try:
        items = provider(project, query, kinds)
    except Exception:  # noqa: BLE001 - memory lookup is best-effort
        return []
    return [dict(item) for item in items if isinstance(item, dict)]


def _safe_load_existing_tasks(
    provider: Optional[ExistingTasksProvider], project: str
) -> List[dict]:
    if provider is None:
        return []
    try:
        items = provider(project)
    except Exception:  # noqa: BLE001 - task summary is best-effort
        return []
    return [dict(item) for item in items if isinstance(item, dict)]


def _format_memories(memories: Sequence[dict], *, limit: int = 25) -> str:
    if not memories:
        return "(none)"
    lines: List[str] = []
    for item in memories[:limit]:
        kind = (
            item.get("type")
            or item.get("memory_type")
            or item.get("kind")
            or item.get("scope")
            or "memory"
        )
        name = (
            item.get("name")
            or item.get("path")
            or item.get("id")
            or "unnamed"
        )
        body = (
            item.get("summary")
            or item.get("content")
            or item.get("description")
            or ""
        )
        body = str(body).strip().replace("\n", " ")
        if len(body) > _MEMORY_CONTENT_LIMIT:
            body = body[:_MEMORY_CONTENT_LIMIT].rstrip() + "..."
        lines.append(f"- [{kind}] {name}: {body}")
    return "\n".join(lines)


def _format_memory_chunk(memories: Sequence[dict]) -> str:
    """Render memories as a standalone context message for the groomer agent."""
    if not memories:
        return ""
    return f"Relevant file memories for this task:\n{_format_memories(memories)}"


def _memory_manager_user_prompt(project: str, chunk: Dict[str, Any]) -> str:
    return (
        f"Project id: {project}\n\n"
        "Find active file-level semantic memories related to the specific task "
        "below. Return ONLY a JSON array of memory objects, each with `type`, "
        "`name`, `path`, `summary`, and `content`. Return `[]` when no memory "
        "is relevant.\n\n"
        f"Task:\n{json.dumps(chunk, indent=2, default=str)}"
    )


def _parse_task_memories(text: str) -> List[dict]:
    """Parse the memory_manager reply into a list of memory objects."""
    try:
        payload: Any = parse_json_response(text, list)
    except ValueError:
        try:
            payload = parse_json_response(text, dict)
        except ValueError:
            return []
        for key in ("results", "memories", "file_memories"):
            candidate = payload.get(key)
            if isinstance(candidate, list):
                payload = candidate
                break
        else:
            return []
    return [dict(item) for item in ensure_list(payload) if isinstance(item, dict)]


def _compact_memories(memories: Sequence[dict], *, limit: int = 15) -> List[dict]:
    compact: List[dict] = []
    for item in memories[:limit]:
        compact.append(
            {
                "type": item.get("type") or item.get("kind") or item.get("scope"),
                "name": item.get("name") or item.get("id"),
                "summary": str(
                    item.get("summary") or item.get("content") or ""
                ).strip()[:280],
            }
        )
    return compact


def _format_compact_memories(memories: Sequence[dict]) -> str:
    if not memories:
        return "(none)"
    lines: List[str] = []
    for item in memories:
        kind = item.get("type") or "memory"
        name = item.get("name") or "unnamed"
        lines.append(f"- [{kind}] {name}: {item.get('summary') or ''}")
    return "\n".join(lines)


def _format_existing_tasks(tasks: Sequence[dict], *, limit: int = 40) -> str:
    if not tasks:
        return "(none)"
    lines: List[str] = []
    for task in tasks[:limit]:
        lines.append(
            f"- {task.get('id', '?')} [{task.get('status', '?')}] "
            f"{task.get('title', '')}".rstrip()
        )
    return "\n".join(lines) or "(none)"


def _other_chunks_summary(chunks: Sequence[dict], current_id: str) -> List[dict]:
    return [
        {
            "id": chunk.get("id"),
            "title": chunk.get("title"),
            "order": chunk.get("order"),
            "summary": chunk.get("summary"),
        }
        for chunk in chunks
        if str(chunk.get("id")) != current_id
    ]


# ----------------------------------------------------------------------
# Prompt builders
# ----------------------------------------------------------------------


def expound_user_prompt(project: str, prompt: str, memories: Sequence[dict]) -> str:
    return (
        f"Project id: {project}\n\n"
        f"Project and task memories:\n{_format_memories(memories)}\n\n"
        f"User request:\n{prompt.strip()}\n\n"
        "Return only the JSON brief object described in the role instructions."
    )


def chunk_user_prompt(
    project: str,
    brief: Dict[str, Any],
    compact: Sequence[dict],
) -> str:
    return (
        f"Project id: {project}\n\n"
        f"Structured brief:\n{json.dumps(brief, indent=2, default=str)}\n\n"
        f"Compact planning memories:\n{_format_compact_memories(compact)}\n\n"
        "Return only the JSON array of chunk objects described in the role "
        "instructions. Make every cross-chunk dependency, input, and output "
        "location explicit."
    )


def groom_user_prompt(
    project: str,
    chunk: Dict[str, Any],
    chunks: Sequence[dict],
    existing_tasks: Sequence[dict],
) -> str:
    others = _other_chunks_summary(chunks, str(chunk.get("id") or ""))
    return (
        f"Project id: {project}\n\n"
        f"Current chunk:\n{json.dumps(chunk, indent=2, default=str)}\n\n"
        f"Other chunks being groomed (avoid overlapping work):\n"
        f"{json.dumps(others, indent=2, default=str)}\n\n"
        f"Existing tasks (compact summary):\n"
        f"{_format_existing_tasks(existing_tasks)}\n\n"
        "Return only the JSON task object described in the role instructions. "
        "Preserve all chunk inputs/outputs and dependency links, and include the "
        "API changes and files to create or modify."
    )


# ----------------------------------------------------------------------
# Normalization and validation
# ----------------------------------------------------------------------


def normalize_chunks(chunks: Sequence[Any]) -> List[dict]:
    """Normalize chunker output into ordered chunk records.

    Missing or blank ids receive a sequential ``task-NNN`` id that does not
    collide with any explicitly provided id.
    """
    explicit_ids = {
        str(raw.get("id")).strip()
        for raw in chunks
        if isinstance(raw, dict) and str(raw.get("id") or "").strip()
    }
    used_ids: set[str] = set()
    normalized: List[dict] = []
    next_id = 1

    def _allocate_id() -> str:
        nonlocal next_id
        while True:
            candidate = f"task-{next_id:03d}"
            next_id += 1
            if candidate not in explicit_ids and candidate not in used_ids:
                return candidate

    for index, raw in enumerate(chunks):
        if not isinstance(raw, dict):
            raise ValueError(f"chunk at position {index} is not an object")
        chunk = dict(raw)
        chunk_id = str(chunk.get("id")).strip() if chunk.get("id") else ""
        if not chunk_id:
            chunk_id = _allocate_id()
        used_ids.add(chunk_id)
        chunk["id"] = chunk_id
        try:
            chunk["order"] = int(chunk.get("order") or index + 1)
        except (TypeError, ValueError):
            chunk["order"] = index + 1
        chunk["depends_on"] = unique_strings(ensure_list(chunk.get("depends_on")))
        chunk["inputs"] = ensure_list(chunk.get("inputs"))
        chunk["outputs"] = ensure_list(chunk.get("outputs"))
        chunk["api_intent"] = ensure_list(chunk.get("api_intent"))
        normalized.append(chunk)

    normalized.sort(key=lambda item: (item["order"], str(item["id"])))
    if not normalized:
        raise ValueError("chunker returned no chunks")
    return normalized


def _validate_ordering(items: Sequence[dict], *, label: str) -> None:
    seen: Dict[str, int] = {}
    for index, item in enumerate(items):
        item_id = str(item.get("id") or "").strip()
        if not item_id:
            raise ValueError(f"{label} at position {index} is missing an id")
        if item_id in seen:
            raise ValueError(f"duplicate {label} id: {item_id}")
        seen[item_id] = index

    for index, item in enumerate(items):
        item_id = str(item["id"])
        for dep in unique_strings(ensure_list(item.get("depends_on"))):
            if dep not in seen:
                raise ValueError(f"{label} {item_id} depends on unknown {label} {dep}")
            if seen[dep] >= index:
                raise ValueError(
                    f"{label} {item_id} depends on {dep}, which is not earlier in order"
                )
        for link in ensure_list(item.get("inputs")):
            if not isinstance(link, dict):
                continue
            from_task = str(link.get("from_task") or "").strip()
            if not from_task:
                continue
            if from_task not in seen:
                raise ValueError(
                    f"{label} {item_id} references input from unknown {label} {from_task}"
                )
            if seen[from_task] >= index:
                raise ValueError(
                    f"{label} {item_id} references input from {from_task}, "
                    "which is not earlier in order"
                )


def validate_tasks(tasks: Sequence[dict]) -> None:
    """Validate groomed tasks for unique ids and earlier-only linkage."""
    _validate_ordering(tasks, label="task")


def _parse_chunks(text: str) -> List[dict]:
    """Parse chunker output into ordered chunks, raising on invalid JSON."""
    try:
        raw_chunks = parse_json_response(text, list)
    except ValueError:
        payload = parse_json_response(text, dict)
        raw_chunks = (
            payload.get("chunks") or payload.get("results") or payload.get("tasks")
        )
        if not isinstance(raw_chunks, list):
            raise ValueError(
                "chunker response did not contain a JSON array of chunks"
            )
    return normalize_chunks(raw_chunks)


def merge_task(chunk: Dict[str, Any], groomed: Optional[Dict[str, Any]]) -> dict:
    """Merge a groomed task with its source chunk.

    The chunk is authoritative for identity, ordering, boundaries, and
    dependencies. Chunk inputs and outputs are always preserved so explicit
    cross-task linkage cannot be dropped during grooming.
    """
    groomed = dict(groomed) if isinstance(groomed, dict) else {}
    merged = dict(groomed)

    chunk_id = str(chunk.get("id") or groomed.get("id") or "").strip()
    if not chunk_id:
        raise ValueError("cannot merge task: chunk is missing an id")

    merged["id"] = chunk_id
    merged["title"] = prefer(groomed.get("title"), chunk.get("title"), chunk_id)
    merged["summary"] = prefer(groomed.get("summary"), chunk.get("summary"), "")
    merged["order"] = int(chunk.get("order") or groomed.get("order") or 0)
    merged["status"] = prefer(groomed.get("status"), "pending")
    merged["ownership"] = prefer(
        chunk.get("ownership"), groomed.get("ownership"), "worker"
    )
    merged["start_boundary"] = prefer(
        chunk.get("start_boundary"), groomed.get("start_boundary"), ""
    )
    merged["stop_boundary"] = prefer(
        chunk.get("stop_boundary"), groomed.get("stop_boundary"), ""
    )

    merged["depends_on"] = unique_strings(
        list(ensure_list(chunk.get("depends_on")))
        + list(ensure_list(groomed.get("depends_on")))
    )
    merged["inputs"] = _merge_links(chunk.get("inputs"), groomed.get("inputs"), "inputs")
    merged["outputs"] = _merge_links(
        chunk.get("outputs"), groomed.get("outputs"), "outputs"
    )

    for field in (
        "requirements",
        "acceptance_criteria",
        "api",
        "files_to_create",
        "files_to_modify",
        "tests",
        "memory_refs",
        "scope",
        "out_of_scope",
    ):
        merged[field] = ensure_list(merged.get(field))

    if chunk.get("api_intent"):
        merged["api_intent"] = ensure_list(chunk.get("api_intent"))
    if not merged["api"] and chunk.get("api_intent"):
        merged["api"] = [
            {"description": str(item)} if not isinstance(item, dict) else dict(item)
            for item in ensure_list(chunk.get("api_intent"))
        ]

    merged["notes"] = str(merged.get("notes") or "")
    return merged


def relabel_task(task: Dict[str, Any], label_map: Dict[str, str]) -> Dict[str, Any]:
    """Rewrite a task's chunk-local handles into the labels the plan reserved.

    Chunk ids are pipeline-local: the chunker numbers them from ``task-001``,
    which says nothing about the plan the tasks land in. :meth:`_fan_out_chunks`
    asks the plan store which labels this run owns, and every reference to a
    chunk handle — the task's own id, its ``depends_on`` entries, and the
    ``from_task`` of its input links — is rewritten here so a second grooming
    pass can never reuse a label that already names a task.
    """
    if not label_map:
        return task
    relabelled = dict(task)
    task_id = str(task.get("id") or "")
    if task_id:
        relabelled["id"] = label_map.get(task_id, task_id)
    relabelled["depends_on"] = [
        label_map.get(str(dependency), dependency)
        for dependency in ensure_list(task.get("depends_on"))
    ]
    for field in ("inputs", "outputs"):
        links = []
        for item in ensure_list(task.get(field)):
            if isinstance(item, dict) and item.get("from_task"):
                item = dict(item)
                from_task = str(item["from_task"])
                item["from_task"] = label_map.get(from_task, from_task)
            links.append(item)
        relabelled[field] = links
    return relabelled


def _task_sort_key(task: Dict[str, Any]) -> tuple:
    try:
        order = int(task.get("order") or 0)
    except (TypeError, ValueError):
        order = 0
    return (order, str(task.get("id") or ""))


# ----------------------------------------------------------------------
# LangGraph pipeline
# ----------------------------------------------------------------------


class TaskGroomer(ModelBacked):
    """LangGraph task grooming pipeline."""

    DEFAULT_MODEL_FACTORY = PIPELINE_MODEL_FACTORY

    def __init__(
        self,
        model: Optional[Any] = None,
        *,
        model_factory: Optional[ModelFactory] = None,
        memory_manager_model: Optional[Any] = None,
        memory_manager_model_factory: Optional[ModelFactory] = None,
        memory_provider: Optional[MemoryProvider] = None,
        existing_tasks_provider: Optional[ExistingTasksProvider] = None,
        store: Optional[SqliteStore] = None,
        persist_tasks: bool = True,
        max_concurrency: int = DEFAULT_GROOM_CONCURRENCY,
        telemetry: Optional[Any] = None,
    ) -> None:
        resolved_concurrency = int(max_concurrency)
        if resolved_concurrency < 1:
            raise ValueError("max_concurrency must be at least 1")
        self._set_model(model, model_factory)
        self._set_telemetry(telemetry, agent=PIPELINE_NAME, stream=PIPELINE_NAME)
        self._memory_manager_model = memory_manager_model
        self._memory_manager_model_factory = (
            memory_manager_model_factory or MEMORY_MANAGER_MODEL_FACTORY
        )
        self._memory_provider = memory_provider
        self._existing_tasks_provider = existing_tasks_provider
        self._store = store
        self._persist_tasks = persist_tasks
        self._max_concurrency = resolved_concurrency
        self._plan_store: Optional[PlanStore] = None
        #: Position the next run's first task is committed at, so a second
        #: grooming pass appends after the tasks already in the plan.
        self._position_base: Optional[int] = None
        self._app: Optional[Any] = None

    @property
    def plan_store(self) -> Optional[PlanStore]:
        """Task-manager plan store used to commit groomed tasks."""
        if not self._persist_tasks:
            return None
        if self._plan_store is None:
            store = self._store or bootstrap_store()
            self._store = store
            self._plan_store = PlanStore(store)
        return self._plan_store

    @property
    def memory_manager_model(self) -> Any:
        return self._resolve_model(
            "_memory_manager_model", self._memory_manager_model_factory
        )

    def _invoke_model(
        self,
        model: Any,
        system_prompt: str,
        user_prompt: str,
        *,
        role: Optional[str] = None,
        stage: Optional[str] = None,
        project: Optional[str] = None,
    ) -> str:
        messages = [
            SystemMessage(content=system_prompt),
            HumanMessage(content=user_prompt),
        ]
        if self._telemetry is None:
            return message_text(model.invoke(messages))
        with self._telemetry.invocation(
            role=role or "other",
            agent=PIPELINE_NAME,
            stream=PIPELINE_NAME,
            project=project or self._telemetry_project,
            entrypoint=PIPELINE_NAME,
            pipeline=PIPELINE_NAME,
            stage=stage,
        ):
            response = model.invoke(messages)
        return message_text(response)

    def invoke(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        role: Optional[str] = None,
        stage: Optional[str] = None,
        project: Optional[str] = None,
    ) -> str:
        return self._invoke_model(
            self.model,
            system_prompt,
            user_prompt,
            role=role,
            stage=stage,
            project=project,
        )

    def _invoke_groomer(
        self,
        system_prompt: str,
        memories: Sequence[dict],
        user_prompt: str,
        *,
        project: Optional[str] = None,
    ) -> str:
        messages: List[Any] = [SystemMessage(content=system_prompt)]
        memory_chunk = _format_memory_chunk(memories)
        if memory_chunk:
            messages.append(HumanMessage(content=memory_chunk))
        messages.append(HumanMessage(content=user_prompt))
        if self._telemetry is None:
            response = self.model.invoke(messages)
            return message_text(response)
        with self._telemetry.invocation(
            role="task_groomer",
            agent=PIPELINE_NAME,
            stream=PIPELINE_NAME,
            project=project or self._telemetry_project,
            entrypoint=PIPELINE_NAME,
            pipeline=PIPELINE_NAME,
            stage="groom",
        ):
            response = self.model.invoke(messages)
        return message_text(response)

    def _invoke_memory_manager(
        self, project: str, chunk: Dict[str, Any]
    ) -> List[dict]:
        try:
            text = self._invoke_model(
                self.memory_manager_model,
                load_role_prompt(MEMORY_MANAGER_ROLE_FILE),
                _memory_manager_user_prompt(project, chunk),
                role="memory_manager",
                stage="groom",
                project=project,
            )
        except Exception:  # noqa: BLE001 - memory lookup is best-effort
            return []
        return _parse_task_memories(text)

    def _fetch_task_memories(
        self, project: str, chunk: Dict[str, Any]
    ) -> List[dict]:
        query = f"{chunk.get('title', '')} {chunk.get('summary', '')}".strip()
        if self._memory_provider is not None:
            return _safe_load_memories(self._memory_provider, project, query, ("file",))
        return self._invoke_memory_manager(project, chunk)

    # -- graph nodes -----------------------------------------------------

    def expound_node(self, state: GroomerState) -> dict:
        if state.get("errors"):
            return {}
        project = str(state.get("project") or "")
        started = time.perf_counter()
        try:
            prompt = str(state.get("prompt") or "").strip()
            if not prompt:
                raise ValueError("no user prompt provided")
            memories = _safe_load_memories(
                self._memory_provider,
                project,
                prompt,
                ("project", "task"),
            )
            self._telemetry_log(
                "stage_start", stage="expound", project=project
            )
            text = self.invoke(
                load_role_prompt(EXPOUND_ROLE_FILE),
                expound_user_prompt(project, prompt, memories),
                role="task_expounder",
                stage="expound",
                project=project,
            )
            brief = parse_json_response(text, dict)
            self._record_stage(project, "expound", started, status="ok")
            return {
                "brief": brief,
                "memories": memories,
                "compact_memories": _compact_memories(memories),
            }
        except Exception as exc:  # noqa: BLE001 - report through output contract
            self._record_stage(project, "expound", started, status="error")
            return {"errors": [f"expound failed: {exc}"]}

    def chunk_node(self, state: GroomerState) -> dict:
        if state.get("errors"):
            return {}
        project = str(state.get("project") or "")
        started = time.perf_counter()
        try:
            brief = state.get("brief") or {}
            compact = state.get("compact_memories") or []
            self._telemetry_log("stage_start", stage="chunk", project=project)
            system_prompt = load_role_prompt(CHUNK_ROLE_FILE)
            base_prompt = chunk_user_prompt(project, brief, compact)
            last_error: Optional[Exception] = None
            for attempt in range(1, _CHUNK_MAX_ATTEMPTS + 1):
                prompt = base_prompt
                if last_error is not None:
                    prompt = (
                        f"{base_prompt}\n\n"
                        f"Your previous response could not be parsed: {last_error}. "
                        "Return only a single valid JSON array of chunk objects "
                        "with no prose, markdown fences, trailing commas, or "
                        "comments."
                    )
                text = self.invoke(
                    system_prompt,
                    prompt,
                    role="task_chunker",
                    stage="chunk",
                    project=project,
                )
                try:
                    chunks = _parse_chunks(text)
                except ValueError as exc:
                    last_error = exc
                    self._telemetry_log(
                        "chunk_retry",
                        stage="chunk",
                        project=project,
                        attempt=attempt,
                        error=str(exc),
                    )
                    if self._telemetry is not None:
                        self._telemetry.record_parse_error(
                            agent=PIPELINE_NAME,
                            error=exc,
                            role="task_chunker",
                            stage="chunk",
                            pipeline=PIPELINE_NAME,
                        )
                        self._telemetry.record_retry(
                            agent=PIPELINE_NAME,
                            role="task_chunker",
                            stage="chunk",
                            pipeline=PIPELINE_NAME,
                            reason="parse_error",
                        )
                    continue
                _validate_ordering(chunks, label="chunk")
                self._record_stage(project, "chunk", started, status="ok")
                return {"chunks": chunks}
            raise ValueError(
                "chunker did not return valid JSON chunks after "
                f"{_CHUNK_MAX_ATTEMPTS} attempts: {last_error}"
            )
        except Exception as exc:  # noqa: BLE001 - report through output contract
            self._record_stage(project, "chunk", started, status="error")
            return {"errors": [f"chunk failed: {exc}"]}

    def _fan_out_chunks(self, state: GroomerState) -> Any:
        if state.get("errors"):
            return END
        chunks = state.get("chunks") or []
        if not chunks:
            return END
        project = str(state.get("project") or "")
        existing_tasks = _safe_load_existing_tasks(
            self._existing_tasks_provider, project
        )
        plan_id = self._resolve_plan_id(project)
        common = {
            "project": project,
            "plan_id": plan_id,
            "chunks": chunks,
            "existing_tasks": existing_tasks,
            "compact_memories": state.get("compact_memories") or [],
            "label_map": self._reserve_labels(plan_id, chunks),
        }
        return [Send("groom_chunk", {**common, "chunk": chunk}) for chunk in chunks]

    def _reserve_labels(self, plan_id: str, chunks: Sequence[dict]) -> Dict[str, str]:
        """Ask the plan store which labels this run's chunks will be given.

        The labels are reserved once, before the fan-out, so every chunk knows
        the label of every other chunk while the graph is still linear; the
        groom nodes then relabel their task before it is committed.
        """
        plan_store = self.plan_store
        if plan_store is None:
            return {}
        labels = plan_store.allocate_task_labels(plan_id, len(chunks))
        self._position_base = plan_store.next_position(plan_id)
        return {
            str(chunk.get("id")): label for chunk, label in zip(chunks, labels)
        }

    def _resolve_plan_id(self, project: str) -> str:
        plan_store = self.plan_store
        if plan_store is None:
            return project
        return ProjectRepository(plan_store.store).resolve_plan_id(project)

    def _commit_task(self, plan_id: str, task: Dict[str, Any]) -> None:
        """Persist one groomed task in ``review`` status as it returns."""
        plan_store = self.plan_store
        if plan_store is None:
            return
        position: Optional[int] = None
        try:
            order = int(task.get("order") or 0)
        except (TypeError, ValueError):
            order = 0
        if order > 0:
            base = getattr(self, "_position_base", None)
            position = (int(base) if base is not None else 0) + order - 1
        saved = plan_store.upsert_task(
            plan_id,
            task,
            position=position,
            author=PIPELINE_NAME,
        )
        self._telemetry_log(
            "task_committed",
            stage="groom",
            plan_id=plan_id,
            task_id=saved.get("id"),
            status=saved.get("status"),
        )

    def groom_chunk_node(self, state: GroomerState) -> dict:
        chunk = state.get("chunk") or {}
        chunk_id = str(chunk.get("id") or "unknown")
        project = str(state.get("project") or "")
        started = time.perf_counter()
        try:
            chunks = state.get("chunks") or []
            existing_tasks = state.get("existing_tasks") or []
            self._telemetry_log(
                "stage_start",
                stage="groom",
                project=project,
                chunk_id=chunk_id,
            )
            memories = self._fetch_task_memories(project, chunk)
            text = self._invoke_groomer(
                load_role_prompt(GROOM_ROLE_FILE),
                memories,
                groom_user_prompt(
                    project,
                    chunk,
                    chunks,
                    existing_tasks,
                ),
                project=project,
            )
            try:
                groomed = parse_json_response(text, dict)
            except ValueError:
                raw = parse_json_response(text, list)
                if not raw or not isinstance(raw[0], dict):
                    raise
                groomed = raw[0]
            task = merge_task(chunk, groomed)
            task = relabel_task(task, state.get("label_map") or {})
            task["status"] = REVIEW_TASK_STATUS
            plan_id = str(state.get("plan_id") or project)
            self._commit_task(plan_id, task)
            self._record_stage(project, "groom", started, status="ok")
            return {"tasks": [task]}
        except Exception as exc:  # noqa: BLE001 - report through output contract
            self._record_stage(project, "groom", started, status="error")
            return {"errors": [f"groom failed for {chunk_id}: {exc}"]}

    def _record_stage(
        self, project: str, stage: str, started: float, *, status: str
    ) -> None:
        if self._telemetry is None:
            return
        self._telemetry.record_stage_run(
            pipeline=PIPELINE_NAME,
            stage=stage,
            agent=PIPELINE_NAME,
            project=project,
            duration_ms=(time.perf_counter() - started) * 1000.0,
            status=status,
        )

    # -- graph assembly --------------------------------------------------

    @staticmethod
    def _route_after_stage(next_node: str) -> Callable[[GroomerState], str]:
        def route(state: GroomerState) -> str:
            return END if state.get("errors") else next_node

        return route

    def build_graph(self) -> Any:
        builder = StateGraph(GroomerState)
        builder.add_node("expound", self.expound_node)
        builder.add_node("chunk", self.chunk_node)
        builder.add_node("groom_chunk", self.groom_chunk_node)

        builder.add_edge(START, "expound")
        builder.add_conditional_edges(
            "expound",
            self._route_after_stage("chunk"),
            {"chunk": "chunk", END: END},
        )
        builder.add_conditional_edges(
            "chunk",
            self._fan_out_chunks,
            {"groom_chunk": "groom_chunk", END: END},
        )
        builder.add_edge("groom_chunk", END)
        return builder.compile()

    @property
    def app(self) -> Any:
        if self._app is None:
            self._app = self.build_graph()
        return self._app

    def _telemetry_log(self, event: str, **fields: Any) -> None:
        telemetry = getattr(self, "_telemetry", None)
        if telemetry is None:
            return
        telemetry.log(
            event,
            agent=PIPELINE_NAME,
            stream=PIPELINE_NAME,
            entrypoint=PIPELINE_NAME,
            **fields,
        )

    def run(self, prompt: str, project: str) -> Dict[str, Any]:
        self._telemetry_project = project
        state = self.app.invoke(
            {"prompt": prompt, "project": project},
            config={"max_concurrency": self._max_concurrency},
        )
        return build_output(state)


def build_output(state: Any) -> Dict[str, Any]:
    """Convert final graph state into the pipeline output contract."""
    state = state or {}
    errors = list(state.get("errors") or [])
    if errors:
        return error_result("; ".join(errors))

    tasks = sorted(list(state.get("tasks") or []), key=_task_sort_key)
    try:
        validate_tasks(tasks)
    except ValueError as exc:
        return error_result(str(exc))

    return ok_result(tasks)


def run_pipeline(
    prompt: str,
    project: str,
    *,
    model: Optional[Any] = None,
    model_factory: Optional[ModelFactory] = None,
    memory_manager_model: Optional[Any] = None,
    memory_manager_model_factory: Optional[ModelFactory] = None,
    memory_provider: Optional[MemoryProvider] = None,
    existing_tasks_provider: Optional[ExistingTasksProvider] = None,
    store: Optional[SqliteStore] = None,
    persist_tasks: bool = True,
    max_concurrency: int = DEFAULT_GROOM_CONCURRENCY,
    telemetry: Optional[Any] = None,
) -> Dict[str, Any]:
    """Run the task grooming pipeline and return the output contract dict."""
    groomer = TaskGroomer(
        model=model,
        model_factory=model_factory,
        memory_manager_model=memory_manager_model,
        memory_manager_model_factory=memory_manager_model_factory,
        memory_provider=memory_provider,
        existing_tasks_provider=existing_tasks_provider,
        store=store,
        persist_tasks=persist_tasks,
        max_concurrency=max_concurrency,
        telemetry=telemetry,
    )
    return groomer.run(prompt, project)


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    stdin: Optional[Any] = None,
    stdout: Optional[Any] = None,
    model: Optional[Any] = None,
    memory_manager_model: Optional[Any] = None,
    store: Optional[SqliteStore] = None,
    persist_tasks: bool = True,
    max_concurrency: int = DEFAULT_GROOM_CONCURRENCY,
    telemetry: Optional[Any] = None,
) -> int:
    """CLI entrypoint. Prompt is read from stdin; JSON is written to stdout."""

    def _runner(
        prompt: str,
        project: str,
        *,
        model: Optional[Any] = None,
        telemetry: Optional[Any] = None,
    ) -> Dict[str, Any]:
        return run_pipeline(
            prompt,
            project,
            model=model,
            memory_manager_model=memory_manager_model,
            store=store,
            persist_tasks=persist_tasks,
            max_concurrency=max_concurrency,
            telemetry=telemetry,
        )

    return run_pipeline_cli(
        _runner,
        description=PIPELINE_DESCRIPTION,
        agent=PIPELINE_NAME,
        stream=PIPELINE_NAME,
        argv=argv,
        stdin=stdin,
        stdout=stdout,
        model=model,
        model_config=PIPELINE_MODEL_CONFIG,
        telemetry=telemetry,
    )


if __name__ == "__main__":
    raise SystemExit(main())
