"""Orchestrator agent: deterministic LangGraph execution loop.

The orchestrator owns execution after the final spec has been approved. It is a
deterministic LangGraph application described in ``docs/SPEC.md``. The graph
alternates between two LLM-backed stages:

1. ``fetch_tasks`` — ask the ``task_manager`` role for pending tasks.
2. ``orchestrate`` — ask the ``orchestrator`` role to work on those tasks.

After each orchestration pass the graph fetches pending tasks again and stops
when:

* no pending tasks remain (clean exit),
* the pending task count is unchanged from the previous iteration (circuit
  breaker),
* the configured iteration limit is reached, or
* any stage records an error.

Entrypoint::

    pdm run python src/orchestrator_agent.py --project <project_id> <<'EOF'
    <optional instructions>
    EOF
"""

from __future__ import annotations

import argparse
import json
import operator
import re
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

_SRC_DIR = Path(__file__).resolve().parent
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from langchain_core.messages import HumanMessage, SystemMessage  # noqa: E402
from langchain_core.tools import BaseTool  # noqa: E402
from langgraph.graph import END, START, StateGraph  # noqa: E402

from model_factory import (  # noqa: E402
    ORCHESTRATOR_AGENT_MODEL_CONFIG,
    TASK_MANAGER_MODEL_CONFIG,
    ModelBacked,
    ModelFactory,
)
from pipelines.base import (  # noqa: E402
    ensure_list,
    error_result,
    load_role_prompt,
    message_text,
    parse_json_response,
)
from tool_loop import (  # noqa: E402
    DEFAULT_MAX_TOOL_ROUNDS,
    ToolLoopBudgetExceeded,
    bind_tools,
    run_tool_loop,
)
from tools.role_tools import resolve_role_tools  # noqa: E402

REPO_ROOT = _SRC_DIR.parent

ORCHESTRATOR_DESCRIPTION = (
    "Orchestrator agent: deterministic LangGraph loop over pending project tasks"
)
ORCHESTRATOR_ROLE_FILE = "orchestrator.agents.md"
TASK_MANAGER_ROLE_FILE = "task_manager.agents.md"
ORCHESTRATOR_ROLE_NAME = "orchestrator"

ORCHESTRATOR_MODEL_FACTORY = ModelFactory(ORCHESTRATOR_AGENT_MODEL_CONFIG)
TASK_MANAGER_MODEL_FACTORY = ModelFactory(TASK_MANAGER_MODEL_CONFIG)

ORCHESTRATOR_PROVIDER_ENV = ORCHESTRATOR_AGENT_MODEL_CONFIG.provider_env
ORCHESTRATOR_MODEL_ENV = ORCHESTRATOR_AGENT_MODEL_CONFIG.model_env
TASK_MANAGER_PROVIDER_ENV = TASK_MANAGER_MODEL_CONFIG.provider_env
TASK_MANAGER_MODEL_ENV = TASK_MANAGER_MODEL_CONFIG.model_env

DEFAULT_MAX_ITERATIONS = 10

#: Plan-scoped artifact name formats
#: (docs/decisions/0006-plan-completion-and-plan-scoped-artifact-names.md).
WORKTREE_PATH_FORMAT = "worktrees/{plan_id}/{task_id}"
TASK_BRANCH_FORMAT = "task/{plan_id}/{task_id}"
CIRCUIT_BREAKER_BRANCH_FORMAT = "circuit-breaker/{plan_id}/{task_id}"

_ARTIFACT_SEGMENT_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


def _artifact_segment(value: Any, *, kind: str, argument: str) -> str:
    """Return ``value`` when it is a valid artifact path/ref segment."""
    text = str(value or "").strip()
    if not text or not _ARTIFACT_SEGMENT_PATTERN.match(text):
        raise ValueError(
            f"{kind} requires a valid {argument} segment matching "
            f"{_ARTIFACT_SEGMENT_PATTERN.pattern}; got {value!r}."
        )
    return text


def _artifact_name(template: str, plan_id: Any, task_id: Any, kind: str) -> str:
    plan_segment = _artifact_segment(plan_id, kind=kind, argument="plan_id")
    task_segment = _artifact_segment(task_id, kind=kind, argument="task_id")
    return template.format(plan_id=plan_segment, task_id=task_segment)


def task_worktree_path(plan_id: str, task_id: str) -> str:
    """Return the plan-scoped worktree path for a task.

    Relative to the project repository root. ``plan_id`` is required so two
    plans reusing a task label never share a directory.
    """
    return _artifact_name(WORKTREE_PATH_FORMAT, plan_id, task_id, "task_worktree_path")


def task_branch_name(plan_id: str, task_id: str) -> str:
    """Return the plan-scoped branch name for a task."""
    return _artifact_name(TASK_BRANCH_FORMAT, plan_id, task_id, "task_branch_name")


def circuit_breaker_branch_name(plan_id: str, task_id: str) -> str:
    """Return the plan-scoped preserved-failure branch name for a task."""
    return _artifact_name(
        CIRCUIT_BREAKER_BRANCH_FORMAT, plan_id, task_id, "circuit_breaker_branch_name"
    )
_HISTORY_CHAR_LIMIT = 8000
_SUMMARY_CHAR_LIMIT = 350

OutputCallback = Callable[[str], None]
PendingTasksProvider = Callable[[str], Sequence[dict]]


class OrchestratorState(TypedDict, total=False):
    """State passed between orchestrator graph nodes."""

    project: str
    prompt: str
    max_iterations: int
    iteration: int
    pending_tasks: List[dict]
    pending_count: int
    previous_pending_count: Optional[int]
    outputs: Annotated[List[str], operator.add]
    errors: Annotated[List[str], operator.add]


# ----------------------------------------------------------------------
# Prompt builders and task parsing
# ----------------------------------------------------------------------


def build_fetch_prompt(project: str) -> str:
    """Build the prompt that asks the task manager for pending tasks."""
    return (
        f"Project id: {project}\n\n"
        "List every task whose status is pending and ready to work on. "
        "Return a JSON array of task objects. Each object must include at "
        "least its `id`, `title`, and `status`. Return only the JSON array."
    )


def describe_task_artifacts(task: Dict[str, Any]) -> Dict[str, Any]:
    """Return ``task`` annotated with its plan-scoped artifact names.

    The names come from :func:`task_worktree_path`, :func:`task_branch_name`
    and :func:`circuit_breaker_branch_name`, so the orchestrator never builds
    them by hand. A task without ``plan_id`` gets no artifact names: a
    label-only name would collide across plans.
    """
    described = dict(task)
    plan_id = str(described.get("plan_id") or "").strip()
    label = str(described.get("task_id") or described.get("id") or "").strip()
    if not plan_id or not label:
        return described
    try:
        described["worktree"] = task_worktree_path(plan_id, label)
        described["branch"] = task_branch_name(plan_id, label)
        described["circuit_breaker_branch"] = circuit_breaker_branch_name(plan_id, label)
    except ValueError:
        return described
    return described


def _format_history(outputs: Sequence[str]) -> str:
    joined = "\n\n---\n\n".join(
        str(item).strip() for item in outputs if str(item).strip()
    )
    if not joined:
        return "(none)"
    if len(joined) > _HISTORY_CHAR_LIMIT:
        joined = joined[-_HISTORY_CHAR_LIMIT:]
    return joined


def build_orchestrate_prompt(
    project: str,
    prompt: str,
    pending_tasks: Sequence[dict],
    iteration: int,
    previous_outputs: Sequence[str],
) -> str:
    """Build the prompt that asks the orchestrator role to work on pending tasks."""
    parts = [
        f"Project id: {project}",
        f"Iteration: {iteration + 1}",
        "Pending tasks:\n"
        + json.dumps(
            [describe_task_artifacts(dict(task)) for task in pending_tasks],
            indent=2,
            default=str,
        ),
    ]
    if prompt.strip():
        parts.append(f"User instructions:\n{prompt.strip()}")
    if previous_outputs:
        parts.append(
            "Previous orchestrator outputs:\n"
            f"{_format_history(previous_outputs)}"
        )
    parts.append(
        "Work on the pending tasks. Use your tools and responsibilities as needed, "
        "and report what was completed."
    )
    return "\n\n".join(parts)


def parse_pending_tasks(text: str) -> List[dict]:
    """Parse a task_manager response into a list of task objects."""
    try:
        payload: Any = parse_json_response(text, list)
    except ValueError:
        payload = parse_json_response(text, dict)
        for key in ("results", "tasks", "pending_tasks", "pending"):
            candidate = payload.get(key)
            if isinstance(candidate, list):
                payload = candidate
                break
        else:
            raise ValueError("task manager response did not contain a task list")

    tasks: List[dict] = []
    for item in ensure_list(payload):
        if not isinstance(item, dict):
            raise ValueError("task manager returned a non-object task")
        tasks.append(dict(item))
    return tasks


# ----------------------------------------------------------------------
# Graph
# ----------------------------------------------------------------------


class OrchestratorAgent(ModelBacked):
    """Deterministic LangGraph loop over pending project tasks."""

    DEFAULT_MODEL_FACTORY = ORCHESTRATOR_MODEL_FACTORY

    def __init__(
        self,
        model: Optional[Any] = None,
        *,
        task_manager_model: Optional[Any] = None,
        model_factory: Optional[ModelFactory] = None,
        task_manager_model_factory: Optional[ModelFactory] = None,
        pending_tasks_provider: Optional[PendingTasksProvider] = None,
        tools: Optional[Sequence[BaseTool]] = None,
        max_tool_rounds: int = DEFAULT_MAX_TOOL_ROUNDS,
        on_output: Optional[OutputCallback] = None,
        telemetry: Optional[Any] = None,
    ) -> None:
        self._set_model(model, model_factory)
        self._set_telemetry(telemetry, agent="orchestrator", stream="orchestrator")
        self._task_manager_model = task_manager_model
        self._task_manager_model_factory = (
            task_manager_model_factory or TASK_MANAGER_MODEL_FACTORY
        )
        self._pending_tasks_provider = pending_tasks_provider
        self._tools = list(tools) if tools is not None else None
        self._max_tool_rounds = int(max_tool_rounds)
        self._on_output = on_output
        self._app: Optional[Any] = None

    @property
    def task_manager_model(self) -> Any:
        return self._resolve_model(
            "_task_manager_model", self._task_manager_model_factory
        )

    def _emit(self, text: str) -> None:
        if self._on_output is None or not text:
            return
        try:
            self._on_output(text)
        except Exception:  # noqa: BLE001 - streaming must not break the graph
            pass

    def _invoke(
        self,
        model: Any,
        system_prompt: str,
        user_prompt: str,
        *,
        stage: str = "orchestrate",
        use_tools: bool = False,
        role: Optional[str] = None,
    ) -> str:
        messages = [
            SystemMessage(content=system_prompt),
            HumanMessage(content=user_prompt),
        ]
        tools = self._resolve_tools() if use_tools else []
        resolved_role = role or (
            "orchestrator" if stage == "orchestrate" else "task_manager"
        )
        telemetry = getattr(self, "_telemetry", None)
        invocation_factory = getattr(telemetry, "invocation", None)
        if not callable(invocation_factory):
            return self._run_invoke(model, messages, tools)

        with invocation_factory(
            role=resolved_role,
            agent="orchestrator",
            stream="orchestrator",
            project=getattr(self, "_telemetry_project", None),
            entrypoint="orchestrator",
            pipeline="orchestrator",
            stage=stage,
        ):
            return self._run_invoke(model, messages, tools)

    def _run_invoke(
        self,
        model: Any,
        messages: List[Any],
        tools: List[BaseTool],
    ) -> str:
        if not tools:
            return message_text(model.invoke(messages))
        response = run_tool_loop(
            bind_tools(model, tools),
            messages,
            tools=tools,
            max_rounds=self._max_tool_rounds,
            on_tool_call=self._log_tool_call,
        )
        return message_text(response)

    def _telemetry_log(self, event: str, **fields: Any) -> None:
        telemetry = getattr(self, "_telemetry", None)
        if telemetry is None:
            return
        fields.setdefault("entrypoint", "orchestrator")
        telemetry.log(
            event,
            agent="orchestrator",
            stream="orchestrator",
            **fields,
        )

    def _resolve_tools(self) -> List[BaseTool]:
        """Return the orchestrator role tool set, resolving it once."""
        if self._tools is None:
            self._tools = list(
                resolve_role_tools(ORCHESTRATOR_ROLE_NAME, root=REPO_ROOT)
            )
        return self._tools

    def _log_tool_call(self, name: str, args: dict, result: Any) -> None:
        self._emit(f"[orchestrate] tool={name} result={str(result)[:200]}")

    def _record_stage(
        self,
        project: str,
        stage: str,
        started: float,
        *,
        status: str = "ok",
    ) -> None:
        telemetry = getattr(self, "_telemetry", None)
        record_stage_run = getattr(telemetry, "record_stage_run", None)
        if not callable(record_stage_run):
            return
        record_stage_run(
            pipeline="orchestrator",
            stage=stage,
            agent="orchestrator",
            project=project,
            duration_ms=(time.perf_counter() - started) * 1000.0,
            status=status,
        )

    def _record_run(
        self,
        project: str,
        started: float,
        *,
        status: str,
        output: Optional[Dict[str, Any]] = None,
    ) -> None:
        telemetry = getattr(self, "_telemetry", None)
        results = (output or {}).get("results") or {}
        stop_reason = results.get("stop_reason")
        if stop_reason is None and status is not None and status != "ok":
            stop_reason = "error"
        record_orchestrator_run = getattr(telemetry, "record_orchestrator_run", None)
        if callable(record_orchestrator_run):
            record_orchestrator_run(
                project=project,
                iterations=results.get("iterations"),
                stop_reason=stop_reason,
            )
        record_pipeline_run = getattr(telemetry, "record_pipeline_run", None)
        if callable(record_pipeline_run):
            record_pipeline_run(
                pipeline="orchestrator",
                agent="orchestrator",
                project=project,
                duration_ms=(time.perf_counter() - started) * 1000.0,
                status=status,
            )

    def _fetch_pending_tasks(self, project: str) -> List[dict]:
        if self._pending_tasks_provider is not None:
            raw = ensure_list(self._pending_tasks_provider(project))
            tasks: List[dict] = []
            for item in raw:
                if not isinstance(item, dict):
                    raise ValueError("pending task provider returned a non-object task")
                tasks.append(dict(item))
            return tasks

        text = self._invoke(
            self.task_manager_model,
            load_role_prompt(TASK_MANAGER_ROLE_FILE),
            build_fetch_prompt(project),
            stage="fetch_tasks",
            role="task_manager",
        )
        try:
            return parse_pending_tasks(text)
        except Exception as exc:  # noqa: BLE001 - re-raised after telemetry
            telemetry = getattr(self, "_telemetry", None)
            record_parse_error = getattr(telemetry, "record_parse_error", None)
            if callable(record_parse_error):
                record_parse_error(
                    agent="task_manager",
                    error=exc,
                    role="task_manager",
                    stage="fetch_tasks",
                    pipeline="orchestrator",
                )
            raise

    # -- graph nodes -----------------------------------------------------

    def fetch_tasks_node(self, state: OrchestratorState) -> dict:
        project = str(state.get("project") or "")
        iteration = int(state.get("iteration") or 0)
        previous = state.get("pending_count")
        self._emit(f"[fetch_tasks] project={project} iteration={iteration}")
        started = time.perf_counter()
        try:
            tasks = self._fetch_pending_tasks(project)
        except Exception as exc:  # noqa: BLE001 - report through output contract
            self._record_stage(project, "fetch_tasks", started, status="error")
            self._emit(f"[fetch_tasks] error={exc}")
            return {"errors": [f"fetch_tasks failed: {exc}"]}

        self._record_stage(project, "fetch_tasks", started, status="ok")
        self._emit(f"[fetch_tasks] pending={len(tasks)}")
        telemetry = getattr(self, "_telemetry", None)
        record_pending = getattr(telemetry, "record_pending_tasks", None)
        if callable(record_pending):
            record_pending(count=len(tasks), project=project)
        return {
            "pending_tasks": tasks,
            "pending_count": len(tasks),
            "previous_pending_count": previous if isinstance(previous, int) else None,
        }

    def orchestrate_node(self, state: OrchestratorState) -> dict:
        project = str(state.get("project") or "")
        pending = list(state.get("pending_tasks") or [])
        iteration = int(state.get("iteration") or 0)
        outputs = list(state.get("outputs") or [])
        self._telemetry_log(
            "stage_start",
            stage="orchestrate",
            project=project,
            iteration=iteration + 1,
            pending_count=len(pending),
        )
        self._emit(f"[orchestrate] iteration={iteration + 1} tasks={len(pending)}")
        started = time.perf_counter()
        try:
            text = self._invoke(
                self.model,
                load_role_prompt(ORCHESTRATOR_ROLE_FILE),
                build_orchestrate_prompt(
                    project,
                    str(state.get("prompt") or ""),
                    pending,
                    iteration,
                    outputs,
                ),
                stage="orchestrate",
                use_tools=True,
            )
        except ToolLoopBudgetExceeded as exc:
            # Running out of tool rounds is a recoverable stop, not a failure:
            # partial progress is kept and the caller decides what to do next.
            self._record_stage(
                project, "orchestrate", started, status="budget_exceeded"
            )
            notice = (
                f"[orchestrate] halted: {exc}. Partial progress retained; "
                "tasks left in_progress are released by the runner."
            )
            self._emit(notice)
            return {"outputs": [notice], "iteration": iteration + 1}
        except Exception as exc:  # noqa: BLE001 - report through output contract
            self._record_stage(project, "orchestrate", started, status="error")
            self._emit(f"[orchestrate] error={exc}")
            return {"errors": [f"orchestrate failed: {exc}"]}

        self._record_stage(project, "orchestrate", started, status="ok")
        self._emit(text)
        return {"outputs": [text], "iteration": iteration + 1}

    # -- routing ---------------------------------------------------------

    @staticmethod
    def _route_after_fetch(state: OrchestratorState) -> str:
        if state.get("errors"):
            return END
        count = state.get("pending_count")
        if count is None:
            return END
        previous = state.get("previous_pending_count")
        if previous is not None and count == previous:
            return END
        if count == 0:
            return END
        if int(state.get("iteration") or 0) >= int(
            state.get("max_iterations") or DEFAULT_MAX_ITERATIONS
        ):
            return END
        return "orchestrate"

    @staticmethod
    def _route_after_orchestrate(state: OrchestratorState) -> str:
        return END if state.get("errors") else "fetch_tasks"

    # -- graph assembly --------------------------------------------------

    def build_graph(self) -> Any:
        builder = StateGraph(OrchestratorState)
        builder.add_node("fetch_tasks", self.fetch_tasks_node)
        builder.add_node("orchestrate", self.orchestrate_node)
        builder.add_edge(START, "fetch_tasks")
        builder.add_conditional_edges(
            "fetch_tasks",
            self._route_after_fetch,
            {"orchestrate": "orchestrate", END: END},
        )
        builder.add_conditional_edges(
            "orchestrate",
            self._route_after_orchestrate,
            {"fetch_tasks": "fetch_tasks", END: END},
        )
        return builder.compile()

    @property
    def app(self) -> Any:
        if self._app is None:
            self._app = self.build_graph()
        return self._app

    def run(
        self,
        prompt: str,
        project: str,
        *,
        max_iterations: int = DEFAULT_MAX_ITERATIONS,
    ) -> Dict[str, Any]:
        self._telemetry_project = project
        self._telemetry_log(
            "agent_start",
            project=project,
            max_iterations=int(max_iterations),
        )
        started = time.perf_counter()
        try:
            state = self.app.invoke(
                {
                    "project": project,
                    "prompt": prompt or "",
                    "max_iterations": int(max_iterations),
                    "iteration": 0,
                }
            )
            output = build_output(state)
        except Exception:
            self._record_run(project, started, status="error")
            raise
        self._record_run(
            project,
            started,
            status="ok" if output.get("ok") else "error",
            output=output,
        )
        return output


# ----------------------------------------------------------------------
# Output contract and entrypoints
# ----------------------------------------------------------------------


def default_pending_tasks_provider(
    project: str, *, store: Optional[Any] = None
) -> List[dict]:
    """Return ready pending tasks for ``project`` from the SQLite plan store."""
    from storage.projects import ProjectRepository
    from storage.sqlite import bootstrap_store
    from storage.task_store import PlanStore

    resolved_store = store or bootstrap_store(repo_root=REPO_ROOT)
    plan_id = ProjectRepository(resolved_store).resolve_plan_id(project)
    return PlanStore(resolved_store).get_pending_tasks(plan_id, ready_only=True)


def release_claimed_tasks(project: str, reason: str, *, store: Optional[Any] = None) -> List[str]:
    """Return tasks left ``in_progress`` by a stopped orchestrator to ``pending``.

    Deterministic cleanup for an aborted run: a task claimed by the orchestrator
    must not stay ``in_progress`` with no orchestrator working it. Each released
    task gets a note recording why the run stopped.
    """
    from storage.projects import ProjectRepository
    from storage.sqlite import bootstrap_store
    from storage.task_store import PlanStore

    resolved_store = store or bootstrap_store(repo_root=REPO_ROOT)
    plans = PlanStore(resolved_store)
    plan_id = ProjectRepository(resolved_store).resolve_plan_id(project)
    released: List[str] = []
    for task in plans.list_tasks(plan_id):
        if task.get("status") != "in_progress":
            continue
        plans.update_task_status(
            plan_id,
            task["id"],
            status="pending",
            notes=f"Orchestrator run stopped: {reason}. Reset to pending.",
            author="orchestrator",
        )
        released.append(str(task["id"]))
    return released


def _release_after_stop(project: str, reason: str) -> str:
    """Release claimed tasks after a failed run; return a status line (best effort)."""
    try:
        released = release_claimed_tasks(project, reason)
    except Exception as exc:  # noqa: BLE001 - cleanup must never mask the failure
        return f"[orchestrator] could not release in_progress tasks: {exc}"
    if not released:
        return ""
    return f"[orchestrator] reset in_progress task(s) to pending: {', '.join(released)}"


def determine_stop_reason(state: OrchestratorState) -> str:
    """Return why the orchestrator loop stopped."""
    if state.get("errors"):
        return "error"
    previous = state.get("previous_pending_count")
    count = state.get("pending_count")
    if previous is not None and count is not None and count == previous:
        return "circuit_breaker"
    if not count:
        return "no_pending_tasks"
    if int(state.get("iteration") or 0) >= int(
        state.get("max_iterations") or DEFAULT_MAX_ITERATIONS
    ):
        return "max_iterations"
    return "completed"


def build_output(state: Any) -> Dict[str, Any]:
    """Convert final graph state into the orchestrator output contract."""
    state = state or {}
    errors = list(state.get("errors") or [])
    if errors:
        payload = error_result("; ".join(errors))
        payload["summary"] = str(payload["error"])[:_SUMMARY_CHAR_LIMIT]
        return payload

    stop_reason = determine_stop_reason(state)
    iterations = int(state.get("iteration") or 0)
    pending_tasks = list(state.get("pending_tasks") or [])
    outputs = list(state.get("outputs") or [])
    summary = f"stopped after {iterations} iteration(s): {stop_reason}"
    if len(summary) > _SUMMARY_CHAR_LIMIT:
        summary = summary[: _SUMMARY_CHAR_LIMIT - 3].rstrip() + "..."

    return {
        "ok": True,
        "summary": summary,
        "results": {
            "stop_reason": stop_reason,
            "iterations": iterations,
            "pending_tasks": pending_tasks,
            "pending_count": len(pending_tasks),
            "previous_pending_count": state.get("previous_pending_count"),
            "outputs": outputs,
        },
    }


def run_orchestrator(
    prompt: str,
    project: str,
    *,
    model: Optional[Any] = None,
    task_manager_model: Optional[Any] = None,
    model_factory: Optional[ModelFactory] = None,
    task_manager_model_factory: Optional[ModelFactory] = None,
    pending_tasks_provider: Optional[PendingTasksProvider] = None,
    max_iterations: int = DEFAULT_MAX_ITERATIONS,
    max_tool_rounds: int = DEFAULT_MAX_TOOL_ROUNDS,
    on_output: Optional[OutputCallback] = None,
    telemetry: Optional[Any] = None,
) -> Dict[str, Any]:
    """Run the orchestrator loop and return the output contract dict."""
    agent = OrchestratorAgent(
        model=model,
        task_manager_model=task_manager_model,
        model_factory=model_factory,
        task_manager_model_factory=task_manager_model_factory,
        pending_tasks_provider=pending_tasks_provider,
        max_tool_rounds=max_tool_rounds,
        on_output=on_output,
        telemetry=telemetry,
    )
    return agent.run(prompt, project, max_iterations=max_iterations)


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    stdin: Optional[Any] = None,
    stdout: Optional[Any] = None,
    model: Optional[Any] = None,
    task_manager_model: Optional[Any] = None,
    pending_tasks_provider: Optional[PendingTasksProvider] = None,
    telemetry: Optional[Any] = None,
) -> int:
    """CLI entrypoint. Streams orchestrator progress to stdout."""
    parser = argparse.ArgumentParser(description=ORCHESTRATOR_DESCRIPTION)
    parser.add_argument("--project", required=True, help="Project id")
    parser.add_argument(
        "--max-iterations",
        type=int,
        default=DEFAULT_MAX_ITERATIONS,
        help="Maximum orchestrator iterations before stopping",
    )
    parser.add_argument(
        "--max-tool-rounds",
        type=int,
        default=DEFAULT_MAX_TOOL_ROUNDS,
        help="Maximum tool rounds per orchestrate pass before it halts",
    )
    parser.add_argument(
        "--loki-url",
        dest="loki_url",
        default=None,
        help="Loki base URL override for telemetry.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    stdin = stdin if stdin is not None else sys.stdin
    stdout = stdout if stdout is not None else sys.stdout
    prompt = stdin.read().strip()

    resolved_telemetry = telemetry
    if resolved_telemetry is None:
        from pipelines.base import resolve_telemetry

        resolved_telemetry = resolve_telemetry(
            default_agent="orchestrator",
            default_stream="orchestrator",
            loki_url=args.loki_url,
        )

    def emit(text: str) -> None:
        if not text:
            return
        stdout.write(text if text.endswith("\n") else text + "\n")
        stdout.flush()

    try:
        try:
            result = run_orchestrator(
                prompt,
                args.project,
                model=model,
                task_manager_model=task_manager_model,
                pending_tasks_provider=(
                    pending_tasks_provider or default_pending_tasks_provider
                ),
                max_iterations=args.max_iterations,
                max_tool_rounds=args.max_tool_rounds,
                on_output=emit,
                telemetry=resolved_telemetry,
            )
        except Exception as exc:  # noqa: BLE001 - surface as an error line
            resolved_telemetry.log(
                "agent_error",
                agent="orchestrator",
                stream="orchestrator",
                entrypoint="orchestrator",
                project=args.project,
                level="error",
                error=str(exc),
            )
            emit(_release_after_stop(args.project, str(exc)))
            emit(f"[orchestrator] error: {exc}")
            return 1

        resolved_telemetry.log(
            "agent_complete",
            agent="orchestrator",
            stream="orchestrator",
            entrypoint="orchestrator",
            project=args.project,
            level="info" if result.get("ok") else "error",
            ok=bool(result.get("ok")),
            summary=result.get("summary"),
        )
        if result.get("ok"):
            stop_reason = str(
                (result.get("results") or {}).get("stop_reason") or "completed"
            )
            release_line = _release_after_stop(
                args.project, f"orchestrator stopped ({stop_reason})"
            )
            if release_line:
                emit(release_line)
            emit(f"[orchestrator] {result.get('summary')}")
            return 0

        release_line = _release_after_stop(
            args.project,
            str(result.get("error") or "orchestrator run stopped with an error"),
        )
        if release_line:
            emit(release_line)
        emit(f"[orchestrator] error: {result.get('error')}")
        return 1
    finally:
        shutdown = getattr(resolved_telemetry, "shutdown", None)
        if callable(shutdown):
            shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
