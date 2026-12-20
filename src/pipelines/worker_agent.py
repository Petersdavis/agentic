"""Worker agent LangGraph pipeline.

Entrypoint::

    pdm run src/pipelines/worker_agent.py --project <project_id> <<'EOF'
    {"task": {...}, "workspace": "/path", "container": "name", "context": [...]}
    EOF

The worker performs implementation work for a selected task inside the
provisioned workspace and Docker container (see ``docs/SPEC.md``).

Graph stages:

1. ``prepare`` — normalize the incoming task, workspace, container, and
   context payload.
2. ``execute`` — run the task against the ``worker`` role prompt with the
   worker role tool set bound, looping until the model stops calling tools.
3. ``finalize`` — assemble the structured output contract.

Output contract: ``ok``, optional ``error``, terse ``summary``, and an
optional ``results`` task execution payload.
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

from langchain_core.tools import BaseTool  # noqa: E402
from langgraph.graph import END, START, StateGraph  # noqa: E402

from model_factory import (  # noqa: E402
    WORKER_AGENT_MODEL_CONFIG,
    ModelBacked,
    ModelFactory,
)
from pipelines.base import (  # noqa: E402
    error_result,
    load_role_prompt,
    run_pipeline_cli,
)
from pipelines.inputs import (  # noqa: E402
    as_dict,
    as_list,
    first_present,
    parse_structured_input,
)
from role_loop import run_role_loop  # noqa: E402
from storage.sqlite import SqliteStore, bootstrap_store  # noqa: E402
from tool_loop import DEFAULT_MAX_TOOL_ROUNDS  # noqa: E402
from tools.role_tools import resolve_role_tools  # noqa: E402
from tools.task_tools import task_payload

PIPELINE_NAME = "worker_agent"
PIPELINE_DESCRIPTION = "Worker agent pipeline: execute a task inside a workspace"
PIPELINE_MODEL_CONFIG = WORKER_AGENT_MODEL_CONFIG
PIPELINE_MODEL_FACTORY = ModelFactory(WORKER_AGENT_MODEL_CONFIG)
PROVIDER_ENV = PIPELINE_MODEL_CONFIG.provider_env
MODEL_ENV = PIPELINE_MODEL_CONFIG.model_env
ROLE_FILE = "worker.agents.md"
ROLE_NAME = "worker"

_SUMMARY_CHAR_LIMIT = 350


class WorkerState(TypedDict, total=False):
    project: str
    prompt: str
    task: Dict[str, Any]
    workspace: str
    container: str
    context: List[Any]
    summary: str
    results: Dict[str, Any]
    errors: Annotated[List[str], operator.add]


def _truncate(text: str, limit: int = _SUMMARY_CHAR_LIMIT) -> str:
    collapsed = " ".join(str(text or "").split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 3].rstrip() + "..."


def build_worker_prompt(state: WorkerState) -> str:
    """Compose the user prompt handed to the worker role."""
    task = state.get("task") or {}
    parts = [
        f"Project id: {state.get('project') or 'default'}",
        f"Workspace: {state.get('workspace') or '(unspecified)'}",
        f"Container: {state.get('container') or '(unspecified)'}",
        f"Task:\n{json.dumps(task, indent=2, default=str)}",
    ]
    context = state.get("context") or []
    if context:
        parts.append(
            "Task-relevant context:\n"
            f"{json.dumps(list(context), indent=2, default=str)}"
        )
    if str(state.get("prompt") or "").strip():
        parts.append(f"Additional instructions:\n{str(state.get('prompt')).strip()}")
    parts.append(
        "Execute this task inside the workspace and container. Report what you "
        "completed, what changed, and any evidence gathered."
    )
    return "\n\n".join(parts)


class WorkerAgent(ModelBacked):
    """LangGraph pipeline executing a task inside a workspace and container."""

    DEFAULT_MODEL_FACTORY = PIPELINE_MODEL_FACTORY

    def __init__(
        self,
        *,
        model: Optional[Any] = None,
        model_factory: Optional[ModelFactory] = None,
        tools: Optional[Sequence[BaseTool]] = None,
        store: Optional[SqliteStore] = None,
        max_tool_rounds: int = DEFAULT_MAX_TOOL_ROUNDS,
        telemetry: Optional[Any] = None,
    ) -> None:
        self._set_model(model, model_factory)
        self._set_telemetry(telemetry, agent=PIPELINE_NAME, stream=PIPELINE_NAME)
        self._tools = list(tools) if tools is not None else None
        self._store = store
        self._max_tool_rounds = int(max_tool_rounds)
        self._app: Optional[Any] = None

    # -- graph nodes -----------------------------------------------------

    def prepare_node(self, state: WorkerState) -> dict:
        if state.get("errors"):
            return {}
        try:
            payload = parse_structured_input(str(state.get("prompt") or ""))
            task = as_dict(first_present(payload, "task", "selected_task"))
            if not task and payload.get("prompt"):
                task = {"title": "Work request", "description": payload["prompt"]}
            if not task:
                raise ValueError("no task provided to worker agent")
            task = task_payload(task)
            workspace = str(
                first_present(payload, "workspace", "workspace_path") or ""
            ).strip()
            container = str(
                first_present(payload, "container", "container_id") or ""
            ).strip()
            context = as_list(first_present(payload, "context") or [])
            return {
                "task": task,
                "workspace": workspace,
                "container": container,
                "context": context,
            }
        except Exception as exc:  # noqa: BLE001 - report through output contract
            return {"errors": [f"prepare failed: {exc}"]}

    def _resolve_tools(self, state: "WorkerState") -> List[BaseTool]:
        """Return the worker role tool set, rooted at the task workspace."""
        if self._tools is not None:
            return self._tools
        workspace = str(state.get("workspace") or "").strip()
        return resolve_role_tools(
            ROLE_NAME,
            store=self._store or bootstrap_store(),
            root=Path(workspace) if workspace else None,
        )

    def execute_node(self, state: WorkerState) -> dict:
        if state.get("errors"):
            return {}
        project = str(state.get("project") or "")
        started = time.perf_counter()
        try:
            self._telemetry_log(
                "stage_start",
                stage="execute",
                project=project,
            )
            text = run_role_loop(
                self.model,
                role=ROLE_NAME,
                system_prompt=load_role_prompt(ROLE_FILE),
                user_prompt=build_worker_prompt(state),
                tools=self._resolve_tools(state),
                max_rounds=self._max_tool_rounds,
                telemetry=self._telemetry,
                agent=PIPELINE_NAME,
                stream=PIPELINE_NAME,
                project=project,
                entrypoint=PIPELINE_NAME,
                pipeline=PIPELINE_NAME,
                stage="execute",
            ).strip()
            self._record_stage(project, started, status="ok")
            results: Dict[str, Any] = {
                "task_id": (state.get("task") or {}).get("id"),
                "workspace": state.get("workspace"),
                "container": state.get("container"),
                "output": text,
            }
            return {"summary": _truncate(text), "results": results}
        except Exception as exc:  # noqa: BLE001 - report through output contract
            self._record_stage(project, started, status="error")
            return {"errors": [f"execute failed: {exc}"]}

    def _record_stage(self, project: str, started: float, *, status: str) -> None:
        if self._telemetry is None:
            return
        self._telemetry.record_stage_run(
            pipeline=PIPELINE_NAME,
            stage="execute",
            agent=PIPELINE_NAME,
            project=project,
            duration_ms=(time.perf_counter() - started) * 1000.0,
            status=status,
        )

    # -- graph assembly --------------------------------------------------

    @staticmethod
    def _route_after_stage(next_node: str) -> Callable[[WorkerState], str]:
        def route(state: WorkerState) -> str:
            return END if state.get("errors") else next_node

        return route

    def build_graph(self) -> Any:
        builder = StateGraph(WorkerState)
        builder.add_node("prepare", self.prepare_node)
        builder.add_node("execute", self.execute_node)
        builder.add_edge(START, "prepare")
        builder.add_conditional_edges(
            "prepare",
            self._route_after_stage("execute"),
            {"execute": "execute", END: END},
        )
        builder.add_edge("execute", END)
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
        state = self.app.invoke({"prompt": prompt, "project": project})
        return build_output(state)


def build_output(state: Any) -> Dict[str, Any]:
    """Convert final graph state into the worker output contract."""
    state = state or {}
    errors = list(state.get("errors") or [])
    if errors:
        payload = error_result("; ".join(errors))
        payload["summary"] = _truncate("; ".join(errors))
        return payload
    summary = _truncate(str(state.get("summary") or "worker task completed"))
    results = dict(state.get("results") or {})
    return {
        "ok": True,
        "summary": summary,
        "results": results,
    }


def run_pipeline(
    prompt: str,
    project: str,
    *,
    model: Optional[Any] = None,
    model_factory: Optional[ModelFactory] = None,
    tools: Optional[Sequence[BaseTool]] = None,
    store: Optional[SqliteStore] = None,
    telemetry: Optional[Any] = None,
) -> Dict[str, Any]:
    """Run the worker agent pipeline and return the output contract dict."""
    agent = WorkerAgent(
        model=model,
        model_factory=model_factory,
        tools=tools,
        store=store,
        telemetry=telemetry,
    )
    return agent.run(prompt, project)


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    stdin: Optional[Any] = None,
    stdout: Optional[Any] = None,
    model: Optional[Any] = None,
    telemetry: Optional[Any] = None,
) -> int:
    def _runner(
        prompt: str,
        project: str,
        *,
        model: Optional[Any] = None,
        telemetry: Optional[Any] = None,
    ) -> Dict[str, Any]:
        return run_pipeline(prompt, project, model=model, telemetry=telemetry)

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
