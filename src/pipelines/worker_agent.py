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
2. ``execute`` — run the task against the ``worker`` role prompt, invoking an
   injected executor for any tool/command requests when provided.
3. ``finalize`` — assemble the structured output contract.

Output contract: ``ok``, optional ``error``, terse ``summary``, and an
optional ``results`` task execution payload.
"""

from __future__ import annotations

import json
import operator
import sys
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

from pipelines.base import (  # noqa: E402
    create_pipeline_model,
    error_result,
    load_role_prompt,
    message_text,
    parse_json_response,
    resolve_model_settings,
    run_pipeline_cli,
)
from pipelines.inputs import (  # noqa: E402
    as_dict,
    as_list,
    first_present,
    parse_structured_input,
)

PIPELINE_NAME = "worker_agent"
PIPELINE_DESCRIPTION = "Worker agent pipeline: execute a task inside a workspace"
PROVIDER_ENV = ("WORKER_AGENT_PROVIDER", "ROLE_CODER_PROVIDER")
MODEL_ENV = ("WORKER_AGENT_MODEL", "ROLE_CODER_MODEL")
ROLE_FILE = "worker.agents.md"

#: Optional callable executing a tool/command request: (command, workspace) -> str
Executor = Callable[[str, str], str]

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


class WorkerAgent:
    """LangGraph pipeline executing a task inside a workspace and container."""

    def __init__(
        self,
        *,
        model: Optional[Any] = None,
        executor: Optional[Executor] = None,
    ) -> None:
        self._model = model
        self._executor = executor
        self._app: Optional[Any] = None

    @property
    def model(self) -> Any:
        if self._model is None:
            provider, model_name = resolve_model_settings(
                provider_env=PROVIDER_ENV, model_env=MODEL_ENV
            )
            self._model = create_pipeline_model(
                provider=provider,
                model=model_name,
                provider_env=PROVIDER_ENV,
                model_env=MODEL_ENV,
            )
        return self._model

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

    def execute_node(self, state: WorkerState) -> dict:
        if state.get("errors"):
            return {}
        try:
            system_prompt = load_role_prompt(ROLE_FILE)
            user_prompt = build_worker_prompt(state)
            response = self.model.invoke(
                [
                    SystemMessage(content=system_prompt),
                    HumanMessage(content=user_prompt),
                ]
            )
            text = message_text(response).strip()
            results: Dict[str, Any] = {
                "task_id": (state.get("task") or {}).get("id"),
                "workspace": state.get("workspace"),
                "container": state.get("container"),
                "output": text,
            }
            command_result = self._maybe_execute_commands(text, state)
            if command_result is not None:
                results["tool_outputs"] = command_result
            return {"summary": _truncate(text), "results": results}
        except Exception as exc:  # noqa: BLE001 - report through output contract
            return {"errors": [f"execute failed: {exc}"]}

    def _maybe_execute_commands(
        self, text: str, state: WorkerState
    ) -> Optional[List[Any]]:
        """Run any JSON-encoded command requests when an executor is injected."""
        if self._executor is None:
            return None
        try:
            payload = parse_json_response(text, dict)
        except ValueError:
            return None
        commands = payload.get("commands")
        if not isinstance(commands, list) or not commands:
            return None
        workspace = str(state.get("workspace") or "")
        outputs: List[Any] = []
        for command in commands:
            try:
                output = self._executor(str(command), workspace)
                outputs.append({"command": str(command), "output": str(output)})
            except Exception as exc:  # noqa: BLE001 - report tool error as evidence
                outputs.append(
                    {"command": str(command), "error": str(exc)}
                )
        return outputs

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

    def run(self, prompt: str, project: str) -> Dict[str, Any]:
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
    executor: Optional[Executor] = None,
) -> Dict[str, Any]:
    """Run the worker agent pipeline and return the output contract dict."""
    agent = WorkerAgent(model=model, executor=executor)
    return agent.run(prompt, project)


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    stdin: Optional[Any] = None,
    stdout: Optional[Any] = None,
    model: Optional[Any] = None,
) -> int:
    def _runner(prompt: str, project: str, *, model: Optional[Any] = None) -> Dict[str, Any]:
        return run_pipeline(prompt, project, model=model)

    return run_pipeline_cli(
        _runner,
        description=PIPELINE_DESCRIPTION,
        argv=argv,
        stdin=stdin,
        stdout=stdout,
        model=model,
        provider_env=PROVIDER_ENV,
        model_env=MODEL_ENV,
    )


if __name__ == "__main__":
    raise SystemExit(main())
