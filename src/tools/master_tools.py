"""Tool registry for the master agent.

Assembles the repository file tools, CLI entrypoint tools, and general-purpose
shell/git/docker/todo tools into the single tool set bound to the master chat
model.
"""

from __future__ import annotations

from pathlib import Path
from typing import List, Optional, Sequence

from langchain_core.tools import BaseTool

from tools.bash_tools import execute_command
from tools.cli_tools import (
    DEFAULT_AGENT_ROLES,
    DEFAULT_PIPELINES,
    build_cli_tools,
)
from tools.docker_tools import docker_exec
from tools.file_tools import build_file_tools
from tools.git_tools import (
    git_commit,
    git_create_branch,
    git_create_worktree,
    git_diff,
    git_remove_worktree,
    git_status,
)
from tools.todo_tools import todo_write

REPO_ROOT = Path(__file__).resolve().parents[2]


def build_master_tools(
    *,
    root: Optional[Path] = None,
    pipelines: Sequence[str] = DEFAULT_PIPELINES,
    roles: Sequence[str] = DEFAULT_AGENT_ROLES,
) -> List[BaseTool]:
    """Build the complete tool set exposed to the master agent."""
    resolved_root = Path(root or REPO_ROOT).resolve()
    return [
        *build_file_tools(root=resolved_root),
        *build_cli_tools(
            root=resolved_root,
            pipelines=pipelines,
            roles=roles,
        ),
        execute_command,
        docker_exec,
        git_status,
        git_diff,
        git_commit,
        git_create_branch,
        git_create_worktree,
        git_remove_worktree,
        todo_write,
    ]
