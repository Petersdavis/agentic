"""Merge agent LangGraph pipeline.

Entrypoint::

    pdm run src/pipelines/merge_agent.py --project <project_id> <<'EOF'
    {"task": {...}, "workspace": "/path", "branch": "task/t1",
     "base_branch": "main", "decision": "approve", "review": {...}}
    EOF

The orchestrator owns the decision to accept a task; this pipeline executes the
approved merge and tears the task workspace down. It refuses to run without an
explicit approval decision in the payload.

Graph stages:

1. ``prepare`` — normalize the task, workspace, branch, base branch, and the
   orchestrator's approval decision.
2. ``merge`` — run the ``merge`` role prompt with the merge role tool set bound
   (`git_merge`, `git_remove_worktree`, `git_delete_branch`, inspection tools).
3. ``finalize`` — assemble the output contract with the merge commit sha.

Output contract: ``ok``, optional ``error``, terse ``summary``, and an optional
``results`` merge payload.
"""

from __future__ import annotations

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

_SRC_DIR = Path(__file__).resolve().parent.parent
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from langchain_core.tools import BaseTool  # noqa: E402
from langgraph.graph import END, START, StateGraph  # noqa: E402

from model_factory import (  # noqa: E402
    MERGE_AGENT_MODEL_CONFIG,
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
    first_present,
    parse_structured_input,
)
from role_loop import run_role_loop  # noqa: E402
from storage.sqlite import SqliteStore, bootstrap_store  # noqa: E402
from tool_loop import DEFAULT_MAX_TOOL_ROUNDS  # noqa: E402
from tools.role_tools import resolve_role_tools  # noqa: E402
from tools.task_tools import task_payload

PIPELINE_NAME = "merge_agent"
PIPELINE_DESCRIPTION = "Merge agent pipeline: merge approved task work and tear down"
PIPELINE_MODEL_CONFIG = MERGE_AGENT_MODEL_CONFIG
PIPELINE_MODEL_FACTORY = ModelFactory(MERGE_AGENT_MODEL_CONFIG)
PROVIDER_ENV = PIPELINE_MODEL_CONFIG.provider_env
MODEL_ENV = PIPELINE_MODEL_CONFIG.model_env
ROLE_FILE = "merge.agents.md"
ROLE_NAME = "merge"

_APPROVED_DECISIONS = frozenset({"approve", "approved", "accept", "accepted", "pass", "ok"})
_SUMMARY_CHAR_LIMIT = 350
_MERGE_SHA_RE = re.compile(r"merge_commit:\s*([0-9a-f]{7,40})")


class MergeState(TypedDict, total=False):
    project: str
    prompt: str
    task: Dict[str, Any]
    workspace: str
    branch: str
    base_branch: str
    decision: str
    review: Dict[str, Any]
    summary: str
    results: Dict[str, Any]
    errors: Annotated[List[str], operator.add]


def _truncate(text: str, limit: int = _SUMMARY_CHAR_LIMIT) -> str:
    collapsed = " ".join(str(text or "").split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 3].rstrip() + "..."


def _json(value: Any) -> str:
    return json.dumps(value, indent=2, default=str)


def build_merge_prompt(state: MergeState) -> str:
    """Compose the user prompt handed to the merge role."""
    task = state.get("task") or {}
    parts = [
        f"Project id: {state.get('project') or 'default'}",
        f"Repository root: {state.get('workspace') or '(unspecified)'}",
        f"Task branch: {state.get('branch') or '(unspecified)'}",
        f"Base branch: {state.get('base_branch') or 'main'}",
        f"Task:\n{task if isinstance(task, str) else _json(task)}",
    ]
    review = state.get("review") or {}
    if review:
        parts.append(f"Orchestrator review decision:\n{_json(review)}")
    parts.append(
        "The orchestrator approved this task. Merge the task branch into the base "
        "branch with a merge commit, then remove the task worktree and delete the "
        "merged task branch. Report the merge commit sha and merged files."
    )
    return "\n\n".join(parts)


def _parse_changed_files(text: str) -> List[str]:
    """Read the ``changed_files:`` block emitted by the ``git_merge`` tool."""
    files: List[str] = []
    capture = False
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped == "changed_files:":
            capture = True
            continue
        if capture:
            if not stripped or stripped.endswith(":"):
                capture = False
                continue
            files.append(stripped)
    return files


def parse_merge_result(text: str, tool_results: Sequence[str] = ()) -> Dict[str, Any]:
    """Extract the merge commit sha and merged files from the merge run.

    The ``git_merge`` tool output is authoritative; the model's final reply is
    only a fallback because it may summarise instead of echoing the sha.
    """
    candidates = [str(item) for item in tool_results if str(item).strip()]
    candidates.append(text or "")
    for candidate in candidates:
        sha_match = _MERGE_SHA_RE.search(candidate)
        if sha_match:
            return {
                "merged": True,
                "merge_commit_sha": sha_match.group(1),
                "merged_files": _parse_changed_files(candidate),
            }
    return {"merged": False, "merge_commit_sha": "", "merged_files": []}


class MergeAgent(ModelBacked):
    """LangGraph pipeline performing the orchestrator-approved merge."""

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
        self._merge_tool_results: List[str] = []
        self._app: Optional[Any] = None

    # -- graph nodes -----------------------------------------------------

    def prepare_node(self, state: MergeState) -> dict:
        if state.get("errors"):
            return {}
        try:
            payload = parse_structured_input(str(state.get("prompt") or ""))
            task = as_dict(first_present(payload, "task", "selected_task"))
            if not task:
                raise ValueError("no task provided to merge agent")
            task = task_payload(task)
            workspace = str(
                first_present(payload, "workspace", "repo_root", "workspace_path") or ""
            ).strip()
            if not workspace:
                raise ValueError("no repository workspace provided to merge agent")
            branch = str(
                first_present(payload, "branch", "task_branch", "branch_name") or ""
            ).strip()
            if not branch:
                raise ValueError("no task branch provided to merge agent")
            base_branch = str(
                first_present(payload, "base_branch", "base") or "main"
            ).strip()
            review = as_dict(first_present(payload, "review") or {})
            decision = str(
                first_present(
                    payload,
                    "decision",
                    "merge_decision",
                    "review_decision",
                )
                or review.get("decision")
                or ""
            ).strip().lower()
            if decision not in _APPROVED_DECISIONS:
                raise ValueError(
                    "merge agent requires an explicit approval decision from the "
                    f"orchestrator; got {decision or '(none)'!r}"
                )
            return {
                "task": task,
                "workspace": workspace,
                "branch": branch,
                "base_branch": base_branch,
                "decision": "approve",
                "review": review,
            }
        except Exception as exc:  # noqa: BLE001 - report through output contract
            return {"errors": [f"prepare failed: {exc}"]}

    def _resolve_tools(self, state: "MergeState") -> List[BaseTool]:
        """Return the merge role tool set, rooted at the repository workspace."""
        if self._tools is not None:
            return self._tools
        workspace = str(state.get("workspace") or "").strip()
        return resolve_role_tools(
            ROLE_NAME,
            store=self._store or bootstrap_store(),
            root=Path(workspace) if workspace else None,
        )

    def merge_node(self, state: MergeState) -> dict:
        if state.get("errors"):
            return {}
        project = str(state.get("project") or "")
        started = time.perf_counter()
        try:
            self._telemetry_log(
                "stage_start",
                stage="merge",
                project=project,
            )
            self._merge_tool_results = []
            text = run_role_loop(
                self.model,
                role=ROLE_NAME,
                system_prompt=load_role_prompt(ROLE_FILE),
                user_prompt=build_merge_prompt(state),
                tools=self._resolve_tools(state),
                max_rounds=self._max_tool_rounds,
                telemetry=self._telemetry,
                agent=PIPELINE_NAME,
                stream=PIPELINE_NAME,
                project=project,
                entrypoint=PIPELINE_NAME,
                pipeline=PIPELINE_NAME,
                stage="merge",
                on_tool_call=self._capture_merge_tool,
            ).strip()
            parsed = parse_merge_result(text, self._merge_tool_results)
            if self._telemetry is not None:
                self._telemetry.record_merge_result(
                    agent=PIPELINE_NAME,
                    merged=parsed["merged"],
                    role=ROLE_NAME,
                    project=project,
                    pipeline=PIPELINE_NAME,
                )
            results: Dict[str, Any] = {
                "task_id": (state.get("task") or {}).get("id"),
                "branch": state.get("branch"),
                "base_branch": state.get("base_branch"),
                "workspace": state.get("workspace"),
                "merged": parsed["merged"],
                "merge_commit_sha": parsed["merge_commit_sha"],
                "merged_files": parsed["merged_files"],
                "output": text,
            }
            if not parsed["merged"]:
                self._record_stage(project, started, status="error")
                return {
                    "errors": [
                        "merge failed: no merge commit reported by the merge agent"
                    ]
                }
            self._record_stage(project, started, status="ok")
            return {"summary": _truncate(text), "results": results}
        except Exception as exc:  # noqa: BLE001 - report through output contract
            self._record_stage(project, started, status="error")
            return {"errors": [f"merge failed: {exc}"]}

    def _capture_merge_tool(self, name: str, args: dict, result: Any) -> None:
        if name == "git_merge":
            self._merge_tool_results.append(str(result))

    def _record_stage(self, project: str, started: float, *, status: str) -> None:
        if self._telemetry is None:
            return
        self._telemetry.record_stage_run(
            pipeline=PIPELINE_NAME,
            stage="merge",
            agent=PIPELINE_NAME,
            project=project,
            duration_ms=(time.perf_counter() - started) * 1000.0,
            status=status,
        )

    # -- graph assembly --------------------------------------------------

    @staticmethod
    def _route_after_stage(next_node: str) -> Callable[[MergeState], str]:
        def route(state: MergeState) -> str:
            return END if state.get("errors") else next_node

        return route

    def build_graph(self) -> Any:
        builder = StateGraph(MergeState)
        builder.add_node("prepare", self.prepare_node)
        builder.add_node("merge", self.merge_node)
        builder.add_edge(START, "prepare")
        builder.add_conditional_edges(
            "prepare",
            self._route_after_stage("merge"),
            {"merge": "merge", END: END},
        )
        builder.add_edge("merge", END)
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
    """Convert final graph state into the merge output contract."""
    state = state or {}
    errors = list(state.get("errors") or [])
    if errors:
        payload = error_result("; ".join(errors))
        payload["summary"] = _truncate("; ".join(errors))
        return payload
    summary = _truncate(str(state.get("summary") or "merge completed"))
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
    """Run the merge agent pipeline and return the output contract dict."""
    agent = MergeAgent(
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
