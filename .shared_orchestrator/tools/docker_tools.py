"""Docker execution tools for running tasks inside isolated project containers."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Dict, List, Optional
from langchain_core.tools import tool

# Import config for secure env forwarding
from config import config
try:
    from telemetry import get_telemetry
except ImportError:
    from ..telemetry import get_telemetry


@tool
def docker_exec(
    image: str,
    command: str,
    workspace_path: str,
    agents_md_path: Optional[str] = None,
    env_vars: Optional[Dict[str, str]] = None,
    timeout: int = 300,
    repo_root: Optional[str] = None,
) -> str:
    """Execute a command inside an isolated Docker container.

    Two mounting modes are supported:

    * **Repo mode** (``repo_root`` supplied): the entire repository is bind-mounted
      at its *original absolute host path* inside the container, and the container
      working directory is set to the worktree's absolute path. This keeps linked
      git worktrees fully functional inside the container, because the worktree's
      ``.git`` file points at ``<repo>/.git/worktrees/<name>`` and that path now
      resolves identically inside and outside the container.

    * **Legacy mode** (no ``repo_root``): only ``workspace_path`` is mounted at
      ``/workspace``. Git commands will not work for linked worktrees in this mode.

    Args:
        image: Docker image name (e.g. 'agentic-pdm:latest', 'agentic-firebase:latest', 'agentic-android:latest').
        command: Command string to execute inside the container.
        workspace_path: Host directory for the task worktree.
        agents_md_path: Optional path to AGENTS.md to mount read-only.
        env_vars: Optional extra environment variables to inject.
        timeout: Execution timeout in seconds.
        repo_root: Optional host path to the repository root. When provided, the
            whole repo is mounted at the same absolute path and the container cwd
            is set to ``workspace_path``.
    """
    abs_workspace = str(Path(workspace_path).resolve())
    if not os.path.exists(abs_workspace):
        return f"Error: Workspace path '{abs_workspace}' does not exist on host."

    abs_repo_root: Optional[str] = None
    if repo_root:
        candidate = str(Path(repo_root).resolve())
        if os.path.isdir(candidate):
            abs_repo_root = candidate

    # Resolve AGENTS.md path if not explicitly provided
    resolved_agents_md = None
    if agents_md_path and os.path.exists(agents_md_path):
        resolved_agents_md = str(Path(agents_md_path).resolve())
    else:
        ws_p = Path(abs_workspace)
        candidates = [
            ws_p / "AGENTS.md",
            ws_p.parent / "AGENTS.md",
            ws_p.parent.parent / "AGENTS.md",
            ws_p.parent.parent / "projects" / "AGENTS.md",
        ]
        for c in candidates:
            if c.is_file():
                resolved_agents_md = str(c.resolve())
                break

    # Build docker run command
    docker_cmd: List[str] = [
        "docker", "run", "--rm",
        "-u", f"{os.getuid()}:{os.getgid()}",
    ]

    has_python_env = False
    top_venv: Optional[Path] = None
    if abs_repo_root:
        # Repo mode: mount the whole repository at its original absolute path so
        # linked worktree gitdir pointers resolve identically inside the container.
        docker_cmd.extend(["-v", f"{abs_repo_root}:{abs_repo_root}"])
        container_workdir = abs_workspace
        repo_root_p = Path(abs_repo_root)
        ws_p_resolved = Path(abs_workspace)
        top_venv = repo_root_p / ".venv"
        has_python_env = top_venv.is_dir() or (repo_root_p / "pyproject.toml").is_file()
        if has_python_env and ws_p_resolved != repo_root_p:
            top_venv.mkdir(exist_ok=True)
            if ws_p_resolved.is_dir():
                (ws_p_resolved / ".venv").mkdir(exist_ok=True)
            wt_venv = str(ws_p_resolved / ".venv")
            docker_cmd.extend(["-v", f"{top_venv}:{wt_venv}"])
        if resolved_agents_md:
            docker_cmd.extend(["-v", f"{resolved_agents_md}:{resolved_agents_md}:ro"])
    else:
        # Legacy mode: mount only the worktree at /workspace.
        docker_cmd.extend(["-v", f"{abs_workspace}:/workspace"])
        container_workdir = "/workspace"
        if resolved_agents_md:
            docker_cmd.extend(["-v", f"{resolved_agents_md}:/workspace/AGENTS.md:ro"])

    docker_cmd.extend([
        "-w", container_workdir,
    ])

    if has_python_env and top_venv is not None:
        active_venv = str(Path(container_workdir) / ".venv")
        if (top_venv / "pyvenv.cfg").is_file():
            docker_cmd.extend(["-e", f"VIRTUAL_ENV={active_venv}"])
        pythonpath_parts = [
            container_workdir,
            f"{active_venv}/lib/python3.14/site-packages",
            "/usr/local/lib/python3.14/site-packages",
        ]
        docker_cmd.extend([
            "-e", f"PATH={active_venv}/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "-e", f"PYTHONPATH={':'.join(pythonpath_parts)}",
        ])

    # Forward runtime secrets from config without persisting to disk
    docker_cmd.extend(config.get_docker_env_args())

    # Add custom extra environment variables if provided
    if env_vars:
        for k, v in env_vars.items():
            docker_cmd.extend(["-e", f"{k}={v}"])

    docker_cmd.extend([image, "sh", "-c", command])

    try:
        res = subprocess.run(
            docker_cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        out = []
        if res.stdout:
            out.append(f"STDOUT:\n{res.stdout.strip()}")
        if res.stderr:
            out.append(f"STDERR:\n{res.stderr.strip()}")
        out.append(f"EXIT CODE: {res.returncode}")

        telemetry = get_telemetry()
        if telemetry:
            telemetry.log_container(
                cmd=command,
                exit_code=res.returncode,
                stdout=res.stdout,
                stderr=res.stderr,
                image=image,
            )

        return "\n\n".join(out)
    except subprocess.TimeoutExpired:
        telemetry = get_telemetry()
        if telemetry:
            telemetry.log_container(
                cmd=command,
                exit_code=-1,
                stderr=f"Timed out after {timeout} seconds",
                image=image,
            )
        return f"Error: Docker command timed out after {timeout} seconds."
    except Exception as e:
        telemetry = get_telemetry()
        if telemetry:
            telemetry.log_container(
                cmd=command,
                exit_code=-1,
                stderr=str(e),
                image=image,
            )
        return f"Error executing docker command: {str(e)}"
