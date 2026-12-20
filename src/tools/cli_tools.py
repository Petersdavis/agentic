"""LangChain tools that invoke project CLI entrypoints for the master agent.

* ``run_pipeline`` runs ``src/pipelines/<pipeline>.py --project <id>`` with an
  optional prompt on stdin.
* ``run_agent`` runs ``src/exec_agent.py <role>.agents.md`` with a prompt on
  stdin.

Subprocess execution is injectable via ``runner`` so tests can assert on the
exact command without spawning child processes.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Callable, List, Optional, Sequence

from langchain_core.tools import BaseTool, tool

REPO_ROOT = Path(__file__).resolve().parents[2]

DEFAULT_PIPELINES: tuple[str, ...] = (
    "task_groomer",
    "repo_ingestion",
    "worker_agent",
    "review_agent",
    "merge_agent",
)
DEFAULT_AGENT_ROLES: tuple[str, ...] = (
    "task_manager",
    "memory_manager",
    "task_groomer",
    "task_expounder",
    "task_chunker",
    "repo_ingestion",
    "orchestrator",
    "reviewer",
    "merge",
)
DEFAULT_COMMAND_TIMEOUT = 600.0
DEFAULT_MAX_OUTPUT_CHARS = 20_000

CommandRunner = Callable[[Sequence[str], str, Path, float], str]


def _truncate_output(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2
    omitted = len(text) - limit
    return (
        f"{text[:half]}\n"
        f"... [{omitted} character(s) omitted] ...\n"
        f"{text[-(limit - half):]}"
    )


def _run_command(
    command: Sequence[str],
    stdin_text: str,
    cwd: Path,
    timeout: float,
) -> str:
    try:
        proc = subprocess.run(
            list(command),
            input=stdin_text,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return f"timed out after {timeout:g}s: {' '.join(command)}"
    except OSError as exc:
        return f"failed to run {' '.join(command)}: {exc}"

    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    lines = [f"exit_code: {proc.returncode}"]
    if stdout:
        lines.append(f"stdout:\n{stdout}")
    if stderr:
        lines.append(f"stderr:\n{stderr}")
    if not stdout and not stderr:
        lines.append("(no output)")
    return "\n".join(lines)


def _normalize_role(role: str) -> str:
    name = str(role or "").strip().lower()
    suffix = ".agents.md"
    if name.endswith(suffix):
        name = name[: -len(suffix)]
    return name


def build_cli_tools(
    *,
    root: Optional[Path] = None,
    pipelines: Sequence[str] = DEFAULT_PIPELINES,
    roles: Sequence[str] = DEFAULT_AGENT_ROLES,
    timeout: float = DEFAULT_COMMAND_TIMEOUT,
    max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
    runner: Optional[CommandRunner] = None,
) -> List[BaseTool]:
    """Build CLI invocation tools bound to ``root`` and allowed entrypoints."""
    resolved_root = Path(root or REPO_ROOT).resolve()
    pipelines_dir = resolved_root / "src" / "pipelines"
    roles_dir = resolved_root / "src" / "roles"
    exec_agent_script = resolved_root / "src" / "exec_agent.py"
    allowed_pipelines = tuple(pipelines)
    allowed_roles = tuple(roles)
    execute = runner or _run_command

    pipeline_summaries = {
        "task_groomer": "turns a request into worker-ready task JSON",
        "repo_ingestion": "rebuilds file/folder memories for a project",
        "worker_agent": "implements a task",
        "review_agent": "validates a task",
        "merge_agent": "merges a task",
    }
    allowed_summaries = "; ".join(
        f"{name} {pipeline_summaries[name]}"
        for name in allowed_pipelines
        if name in pipeline_summaries
    )
    pipeline_description = (
        "Run a repository pipeline CLI with a project id and optional stdin "
        "prompt. Allowed pipelines: "
        f"{', '.join(allowed_pipelines)}"
        + (f". {allowed_summaries}" if allowed_summaries else "")
        + ". Returns exit code and captured stdout/stderr."
    )
    agent_description = (
        "Invoke a role through the generic role runner (src/exec_agent.py) "
        "with a prompt on stdin. Allowed roles: "
        f"{', '.join(allowed_roles)}. Use for task_manager and memory_manager "
        "CRUD or curation requests."
    )

    @tool("run_pipeline", description=pipeline_description)
    def run_pipeline(
        pipeline: str,
        project: str,
        prompt: str = "",
        dry_run: bool = False,
        limit_files: Optional[int] = None,
        limit_folders: Optional[int] = None,
    ) -> str:
        name = str(pipeline or "").strip()
        if name not in allowed_pipelines:
            return (
                f"unknown pipeline '{name}'; allowed: "
                f"{', '.join(allowed_pipelines)}"
            )
        if not str(project or "").strip():
            return "run_pipeline requires a non-empty project id"
        script = pipelines_dir / f"{name}.py"
        if not script.is_file():
            return f"pipeline script not found: {script}"
        if name != "repo_ingestion" and not str(prompt or "").strip():
            return f"pipeline '{name}' requires a non-empty prompt"
        if name != "repo_ingestion" and (
            dry_run or limit_files is not None or limit_folders is not None
        ):
            return (
                "dry_run, limit_files, and limit_folders only apply to "
                "repo_ingestion"
            )

        command: List[str] = [
            sys.executable,
            str(script),
            "--project",
            str(project).strip(),
        ]
        if name == "repo_ingestion":
            if dry_run:
                command.append("--dry-run")
            if limit_files is not None:
                command.extend(["--limit-files", str(limit_files)])
            if limit_folders is not None:
                command.extend(["--limit-folders", str(limit_folders)])

        output = execute(command, str(prompt or ""), resolved_root, timeout)
        return _truncate_output(output, max_output_chars)

    @tool("run_agent", description=agent_description)
    def run_agent(role: str, prompt: str) -> str:
        name = _normalize_role(role)
        if name not in allowed_roles:
            return f"unknown role '{role}'; allowed: {', '.join(allowed_roles)}"
        if not str(prompt or "").strip():
            return "run_agent requires a non-empty prompt"
        role_file = roles_dir / f"{name}.agents.md"
        if not role_file.is_file():
            return f"role file not found: {role_file}"
        if not exec_agent_script.is_file():
            return f"exec_agent script not found: {exec_agent_script}"

        command: List[str] = [
            sys.executable,
            str(exec_agent_script),
            str(role_file),
        ]
        output = execute(command, str(prompt), resolved_root, timeout)
        return _truncate_output(output, max_output_chars)

    return [run_pipeline, run_agent]
