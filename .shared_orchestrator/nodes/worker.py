"""Worker / Code Writer node execution logic."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage

from config import config
from models import get_agent_with_tools, load_role_prompt
from workspace import EphemeralWorkspace, WorkspaceManager

try:
    from tools import get_coder_tools
except ImportError:
    from ..tools import get_coder_tools

try:
    from memory import parse_structured_memories_from_logs
    from plan_manager import update_task_scratch_notes
    from state import AgentState
except ImportError:
    from ..memory import parse_structured_memories_from_logs
    from ..plan_manager import update_task_scratch_notes
    from ..state import AgentState


def build_worker_task_prompt(
    task_id: str,
    task_spec: Dict[str, Any],
    ws: EphemeralWorkspace,
    repo_root: Path,
    feedback: str = "",
    memory_context: str = "",
) -> str:
    """Build the worker prompt with orchestrator-injected memory context and discovery instructions."""
    proj_name = repo_root.name
    raw_context = task_spec.get("context", [])
    normalized_context: List[str] = []
    for c in raw_context:
        c_str = str(c)
        if c_str.startswith(f"projects/{proj_name}/"):
            normalized_context.append(c_str[len(f"projects/{proj_name}/"):])
        elif c_str.startswith(f"{proj_name}/"):
            normalized_context.append(c_str[len(f"{proj_name}/"):])
        else:
            normalized_context.append(c_str)

    container_workdir = str(ws.worktree_path.resolve())
    agents_md_hint = (
        str(ws.agents_md_path.resolve()) if ws.agents_md_path else f"{container_workdir}/AGENTS.md"
    )
    effective_memory_context = (memory_context or str(task_spec.get("memory_context") or "")).strip()
    memory_section = f"\n{effective_memory_context}\n" if effective_memory_context else ""

    return (
        f"Task ID: {task_id}\n"
        f"Title: {task_spec.get('title')}\n"
        f"Requirements:\n"
        + "\n".join(f"- {r}" for r in task_spec.get("requirements", []))
        + f"\nContext globs: {normalized_context}\n"
        f"Execution Environment: Isolated Docker Container ({ws.docker_image})\n"
        f"Workspace (container cwd): {container_workdir}\n"
        f"Collaboration Rules: {agents_md_hint}\n"
        f"Prior feedback: {feedback or 'None'}\n"
        f"{memory_section}\n"
        f"You are executing inside an isolated Docker container whose working directory is {container_workdir}.\n"
        "The repository is mounted at its original absolute path, so git commands work normally.\n"
        "WORKFLOW INSTRUCTIONS:\n"
        "1. After brief initial exploration, call `todo_write` to create a structured checklist covering all requirements, implementation passes, unit tests, and final requirement review.\n"
        "2. Avoid writing monolithic files in a single tool call. Establish sensible file/module boundaries and refactor into submodules when appropriate.\n"
        "3. When greenfielding a file, complete it in multiple passes: "
        "(a) first stub in the API (types, signatures, docstrings, `NotImplementedError` placeholders) using `write_file`, "
        "(b) implement the functions incrementally across focused passes using `replace_file_content`, "
        "(c) write and execute unit tests using `execute_command`, and "
        "(d) review the implemented functions and tests against all task requirements while updating `todo_write`.\n"
        "4. If you discover reusable project conventions, architectural facts, or non-obvious gotchas, emit a structured log line: "
        '`[MEMORY] {"category": "convention|architecture|gotcha|dependency|test|discovery", "summary": "...", "content": "...", "tags": ["..."]}`.\n'
        "Every attempt MUST leave working, validated file changes in the workspace."
    )


def execute_worker_tool(
    tool_name: str,
    tool_args: Dict[str, Any],
    tool_map: Dict[str, Any],
    ws: EphemeralWorkspace,
    repo_root: Path,
    workspace_manager: WorkspaceManager,
    effective_project_dir: Optional[Path] = None,
) -> str:
    """Anchors tool execution (file ops, bash commands, git) into the ephemeral workspace and Docker."""
    if tool_name not in tool_map:
        return f"Error: Tool '{tool_name}' is not recognized."

    tool_obj = tool_map[tool_name]
    ws_root = ws.worktree_path.resolve()
    proj_name = repo_root.name
    effective_args = dict(tool_args) if isinstance(tool_args, dict) else {}

    # Base directory for relative paths: effective_project_dir if provided and exists, else ws_root
    base_dir = effective_project_dir if (effective_project_dir and effective_project_dir.exists()) else ws_root

    # 1. Shell command execution inside isolated Docker container
    if tool_name == "execute_command":
        cmd = effective_args.get("command", "")
        timeout = effective_args.get("timeout", 300)
        # If explicit cwd is passed and differs from container, or if docker run fails/in test mode,
        # execute_command tool can execute with effective cwd.
        if effective_args.get("in_container") is False or effective_project_dir != ws_root:
            effective_args["cwd"] = str(base_dir)
            try:
                return str(tool_obj.invoke(effective_args))
            except Exception:
                pass
        return workspace_manager.run_in_container(ws, command=cmd, timeout=timeout)

    # 2. Docker container execution
    if tool_name == "docker_exec":
        effective_args["workspace_path"] = str(ws_root)
        # Mount the whole repo at its original absolute path so linked-worktree
        # gitdir pointers resolve inside the container.
        effective_args["repo_root"] = str(repo_root.resolve())
        if ws.agents_md_path:
            effective_args["agents_md_path"] = str(ws.agents_md_path)
        if not effective_args.get("image"):
            effective_args["image"] = ws.docker_image
        try:
            return str(tool_obj.invoke(effective_args))
        except Exception as e:
            return f"Error executing docker tool: {str(e)}"

    # 3. Handle file path parameter for filesystem tools
    if "path" in effective_args:
        raw_path = str(effective_args["path"]).strip()
        if not raw_path or raw_path in (".", "./", "/workspace", "/workspace/"):
            target_path = ws_root
        elif raw_path in ("AGENTS.md", "/workspace/AGENTS.md"):
            if (ws_root / "AGENTS.md").is_file():
                target_path = ws_root / "AGENTS.md"
            elif ws.agents_md_path and ws.agents_md_path.is_file():
                target_path = ws.agents_md_path.resolve()
            else:
                target_path = ws_root / "AGENTS.md"
        elif raw_path.startswith("/workspace/"):
            rel = raw_path[len("/workspace/"):].lstrip("/")
            target_path = (ws_root / rel).resolve()
        elif raw_path.startswith(f"projects/{proj_name}/"):
            rel = raw_path[len(f"projects/{proj_name}/"):].lstrip("/")
            target_path = (base_dir / rel).resolve()
        elif raw_path.startswith(f"{proj_name}/"):
            rel = raw_path[len(f"{proj_name}/"):].lstrip("/")
            target_path = (base_dir / rel).resolve()
        elif Path(raw_path).is_absolute():
            resolved_raw = Path(raw_path).resolve()
            if raw_path.startswith(str(ws_root)) or (
                ws.agents_md_path and resolved_raw == ws.agents_md_path.resolve()
            ):
                target_path = resolved_raw
            else:
                return f"Error: Access denied. Path '{raw_path}' is outside the authorized workspace (/workspace)."
        else:
            target_path = (base_dir / raw_path).resolve()

        # Enforce boundary: must be inside ws_root OR the authorized agents_md_path
        is_authorized_agents = (
            ws.agents_md_path
            and target_path == ws.agents_md_path.resolve()
            and tool_name == "read_file"
        )
        if not is_authorized_agents:
            try:
                target_path.relative_to(ws_root)
            except ValueError:
                return f"Error: Access denied. Path '{raw_path}' is outside the authorized workspace (/workspace)."

        effective_args["path"] = str(target_path)

    # 4. Handle cwd parameter for git tools
    if "cwd" in effective_args or tool_name in ("git_status", "git_diff", "git_commit"):
        effective_args["cwd"] = str(ws_root)

    try:
        res = tool_obj.invoke(effective_args)
        return str(res)
    except Exception as e:
        return f"Error executing tool '{tool_name}': {str(e)}"


def code_writer_node_exec(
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
    """Executes code writing, tool calling, and validation in ephemeral workspace.

    ``prompt`` / ``system_prompt`` let the generic ``workspace_edit`` verb drive
    this node with a prompt rendered from the node's ``context:`` bundle.  When
    they are omitted the legacy :func:`build_worker_task_prompt` is used, so
    direct callers keep working.
    """
    task_id = state.get("current_task_id", "")
    if not task_id:
        return {"logs": state.get("logs", []) + ["No active task for code_writer."]}

    import time as _time

    _worker_started_at = _time.perf_counter()
    attempts = state.get("attempt_count", 0) + 1
    task_spec = state.get("current_task", {})
    ws_path = Path(state["workspace_path"])
    ws = EphemeralWorkspace(
        task_id=task_id,
        repo_root=repo_root,
        worktree_path=ws_path,
        branch_name=state.get("workspace_branch", f"task/{task_id}"),
        base_branch=state.get("base_branch") or workspace_manager.get_current_branch(),
        docker_image=workspace_manager.default_image,
        agents_md_path=workspace_manager._resolve_agents_md(),
    )
    workspace_manager.ensure_worktree(ws)

    logs = state.get("logs", []) + [
        f"[Worker Agent] Executing {task_id} (Attempt {attempts})."
    ]

    # Check for feedback from prior reviewer rejection
    feedback = state.get("feedback", "")
    if feedback:
        logs.append(f"[Worker Agent] Addressing reviewer feedback: {feedback}")

    suggested_skills = state.get("suggested_skills") or task_spec.get("suggested_skills") or []
    if telemetry:
        skills_note = (
            f"\nOrchestrator-Suggested Skills: {', '.join(suggested_skills)}"
            if suggested_skills
            else ""
        )
        telemetry.log_worker(
            f"Starting work on '{task_id}' (Attempt {attempts}). Worktree: {ws_path}."
            + skills_note
            + (f"\nPrior Feedback:\n{feedback}" if feedback else "")
        )

    # Execute custom validation / code writer runner if supplied
    val_output = ""
    if validation_runner:
        val_output = validation_runner(ws, task_spec, attempts, feedback)
    else:
        # Check if LLM agent can be invoked
        coder_valid = config.validate_keys(["coder"]).get("coder", False)
        if coder_valid:
            tools = get_coder_tools()
            tool_map = {t.name: t for t in tools}
            agent = get_agent_with_tools("coder", tools=tools)
            effective_system_prompt = system_prompt or load_role_prompt("coder")
            task_prompt = prompt or build_worker_task_prompt(
                task_id=task_id,
                task_spec=task_spec,
                ws=ws,
                repo_root=repo_root,
                feedback=feedback,
                memory_context=state.get("memory_context", ""),
            )

            messages: List[Any] = [
                SystemMessage(content=effective_system_prompt),
                HumanMessage(content=task_prompt),
            ]

            # Tool-call budget per attempt. Configurable so multi-pass tasks
            # (stub -> implement -> test -> review) and long builds are not
            # cut off mid-execution. Override with AGENTIC_MAX_ITERATIONS.
            try:
                max_iterations = int(os.environ.get("AGENTIC_MAX_ITERATIONS", "120"))
            except ValueError:
                max_iterations = 120
            collected_outputs: List[str] = []
            effective_project_dir = ws.worktree_path.resolve()

            # Observability accumulators for this worker agent execution.
            worker_command_count = 0
            worker_input_tokens = 0
            worker_output_tokens = 0
            worker_total_tokens = 0
            try:
                from observability import extract_token_usage as _extract_usage
            except Exception:  # noqa: BLE001
                _extract_usage = None  # type: ignore[assignment]

            for step in range(max_iterations):
                try:
                    resp = agent.invoke(messages)
                except Exception as e:
                    err_msg = f"LLM execution error at step {step + 1}: {str(e)}"
                    logs.append(f"[Worker Agent] {err_msg}")
                    collected_outputs.append(err_msg)
                    break

                if _extract_usage is not None:
                    _usage = _extract_usage(resp)
                    worker_input_tokens += _usage.get("input_tokens", 0)
                    worker_output_tokens += _usage.get("output_tokens", 0)
                    worker_total_tokens += _usage.get("total_tokens", 0)

                resp_text = str(resp.content).strip() if resp.content else ""
                if resp_text:
                    collected_outputs.append(resp_text)

                tool_calls = list(getattr(resp, "tool_calls", None) or [])
                invalid_tool_calls = list(getattr(resp, "invalid_tool_calls", None) or [])
                resp_meta = getattr(resp, "response_metadata", None) or {}
                finish_reason = (
                    resp_meta.get("finish_reason")
                    or resp_meta.get("stop_reason")
                    or ""
                )
                was_truncated = bool(invalid_tool_calls) or (
                    not tool_calls and finish_reason in ("length", "max_tokens")
                )

                if was_truncated:
                    invalid_names = [
                        (tc.get("name") or "unknown")
                        for tc in invalid_tool_calls
                        if isinstance(tc, dict)
                    ]
                    warn_log = (
                        f"[Tool Call {step + 1} Truncated] Output hit token limit "
                        f"(finish_reason={finish_reason!r}, invalid_tool_calls={invalid_names}). "
                        "Instructing agent to retry in smaller passes."
                    )
                    logs.append(f"[Worker Agent] {warn_log}")
                    if telemetry:
                        telemetry.log_worker(warn_log)

                    # Sanitize invalid_tool_calls and raw additional_kwargs['tool_calls']
                    # so subsequent model invocations do not fail API schema validation.
                    if hasattr(resp, "invalid_tool_calls"):
                        resp.invalid_tool_calls = []
                    if isinstance(getattr(resp, "additional_kwargs", None), dict):
                        resp.additional_kwargs.pop("tool_calls", None)
                    if not tool_calls and not resp.content:
                        resp.content = "[Tool call truncated due to output token limit]"

                messages.append(resp)

                if not tool_calls and not was_truncated:
                    # Agent completed turn normally with no further tool calls
                    break

                for tc in tool_calls:
                    tc_name = tc.get("name", "")
                    tc_args = dict(tc.get("args", {}))
                    tc_id = tc.get("id", f"call_{step}_{tc_name}")

                    if tc_name in ("execute_command", "run_command", "bash"):
                        worker_command_count += 1

                    tool_result = execute_worker_tool(
                        tool_name=tc_name,
                        tool_args=tc_args,
                        tool_map=tool_map,
                        ws=ws,
                        repo_root=repo_root,
                        workspace_manager=workspace_manager,
                        effective_project_dir=effective_project_dir,
                    )

                    if telemetry:
                        telemetry.log_worker(
                            f"[Tool Call {step + 1}] {tc_name} -> {str(tool_result)[:300]}"
                        )

                    messages.append(
                        ToolMessage(
                            tool_call_id=tc_id,
                            content=str(tool_result),
                            name=tc_name,
                        )
                    )

                if was_truncated:
                    trunc_target = ", ".join(invalid_names) if invalid_names else "tool call"
                    messages.append(
                        HumanMessage(
                            content=(
                                f"WARNING: Your previous `{trunc_target}` was truncated because it exceeded "
                                "the output token limit, so it was NOT executed.\n"
                                "Do NOT attempt to write an entire large file in a single `write_file` call. Instead:\n"
                                "1. First use `write_file` to stub the module API (imports, data types, and function/method "
                                "signatures with docstrings and `raise NotImplementedError()`).\n"
                                "2. Then implement the functions in smaller, focused passes using `replace_file_content` "
                                "(or split into cohesive submodules if appropriate).\n"
                                "3. Update your `todo_write` checklist after each pass."
                            )
                        )
                    )

            val_output = "\n\n".join(collected_outputs).strip()
            if not val_output:
                val_output = "Code modifications executed in workspace."
        else:
            # Deterministic fallback when API keys are not loaded
            val_output = "Code modifications executed in workspace."

    # Stage and commit any worktree changes
    commit_msg = f"feat({task_id}): implement task requirements (attempt {attempts})"
    workspace_manager.commit_worktree_changes(ws, commit_msg)

    # Inspect diff for review
    diff_res = subprocess.run(
        ["git", "diff", f"{ws.base_branch}...{ws.branch_name}"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
    )
    current_diff = diff_res.stdout.strip()

    diff_line_count = len(current_diff.splitlines()) if current_diff else 0
    worker_duration_ms = (_time.perf_counter() - _worker_started_at) * 1000.0

    if telemetry:
        telemetry.log_worker(
            f"Attempt {attempts} completed for '{task_id}'. Validation output:\n{val_output[:300]}"
            + (f"\nDiff:\n{current_diff}" if current_diff else "\nNo git diff produced.")
        )
        # Structured observability event: tokens, model, command count, diff
        # lines and span duration for this worker agent execution.
        try:
            from observability import resolve_model_name as _resolve_model_name

            _worker_model = _resolve_model_name("coder")
        except Exception:  # noqa: BLE001
            _worker_model = None
        try:
            telemetry.log_agent_event(
                agent="code_writer",
                stream="worker",
                thread_id=state.get("thread_id"),
                span_id=state.get("span_id"),
                conversation_id=state.get("conversation_id"),
                model=_worker_model,
                input_tokens=worker_input_tokens or None,
                output_tokens=worker_output_tokens or None,
                total_tokens=worker_total_tokens or None,
                command_count=worker_command_count,
                diff_lines=diff_line_count,
                duration_ms=worker_duration_ms,
                extra={"task_id": task_id, "attempt": attempts},
            )
        except Exception:  # noqa: BLE001
            pass
        emitted_discoveries = parse_structured_memories_from_logs(val_output)
        for disc in emitted_discoveries:
            payload = disc.to_dict()
            payload.pop("raw_excerpt", None)
            import json as _json

            telemetry.log_worker(f"[MEMORY] {_json.dumps(payload)}")
            telemetry.log_orchestrator(
                f"Worker emitted structured memory discovery on '{task_id}': {_json.dumps(payload)}"
            )

    # Update localized task scratchpad
    update_task_scratch_notes(
        task_id,
        f"Attempt {attempts}: Executed changes. Validation: {val_output[:200]}",
        status="review",
        plan_id=plan_id,
        store=store,
    )

    return {
        "attempt_count": attempts,
        "diff": current_diff,
        "validation_output": val_output,
        "logs": logs,
    }
