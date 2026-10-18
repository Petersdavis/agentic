"""Git management tools for LangGraph agents."""

from __future__ import annotations

import os
import subprocess
from typing import Optional
from langchain_core.tools import tool


def _run_git(args: list[str], cwd: Optional[str] = None, timeout: int = 60) -> subprocess.CompletedProcess:
    effective_cwd = cwd or os.getcwd()
    return subprocess.run(
        ["git"] + args,
        cwd=effective_cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


@tool
def git_status(cwd: Optional[str] = None) -> str:
    """Get current git status in short format.
    
    Args:
        cwd: Repository working directory.
    """
    res = _run_git(["status", "-s"], cwd=cwd)
    if res.returncode != 0:
        return f"Git error: {res.stderr.strip()}"
    return res.stdout.strip() if res.stdout.strip() else "Working tree clean."


@tool
def git_diff(cwd: Optional[str] = None, staged_only: bool = False) -> str:
    """View git diff for working tree or staged changes.
    
    Args:
        cwd: Repository working directory.
        staged_only: If True, inspect staged changes (--cached).
    """
    args = ["diff", "--cached"] if staged_only else ["diff"]
    res = _run_git(args, cwd=cwd)
    if res.returncode != 0:
        return f"Git error: {res.stderr.strip()}"
    return res.stdout.strip() if res.stdout.strip() else "No differences found."


@tool
def git_commit(message: str, cwd: Optional[str] = None) -> str:
    """Stage all tracked and untracked changes and create a commit.
    
    Args:
        message: Conventional commit message.
        cwd: Repository working directory.
    """
    add_res = _run_git(["add", "-A"], cwd=cwd)
    if add_res.returncode != 0:
        return f"Git add error: {add_res.stderr.strip()}"

    commit_res = _run_git(["commit", "-m", message], cwd=cwd)
    if commit_res.returncode != 0:
        return f"Git commit error: {commit_res.stderr.strip()}"
    return f"Successfully committed: {commit_res.stdout.strip()}"


@tool
def git_create_branch(branch_name: str, cwd: Optional[str] = None) -> str:
    """Create and checkout a new branch.
    
    Args:
        branch_name: Branch name to create.
        cwd: Repository working directory.
    """
    res = _run_git(["checkout", "-b", branch_name], cwd=cwd)
    if res.returncode != 0:
        return f"Git checkout error: {res.stderr.strip()}"
    return f"Switched to branch '{branch_name}'."


@tool
def git_create_worktree(worktree_path: str, branch_name: str, cwd: Optional[str] = None) -> str:
    """Create an isolated git worktree for an ephemeral task.
    
    Args:
        worktree_path: Directory path for the worktree.
        branch_name: Name of branch for the worktree.
        cwd: Root repository directory.
    """
    res = _run_git(["worktree", "add", "-b", branch_name, worktree_path], cwd=cwd)
    if res.returncode != 0:
        return f"Git worktree error: {res.stderr.strip()}"
    return f"Created worktree at '{worktree_path}' on branch '{branch_name}'."


@tool
def git_remove_worktree(worktree_path: str, cwd: Optional[str] = None) -> str:
    """Remove a git worktree and clean up references.
    
    Args:
        worktree_path: Path of worktree to remove.
        cwd: Root repository directory.
    """
    res = _run_git(["worktree", "remove", "--force", worktree_path], cwd=cwd)
    if res.returncode != 0:
        return f"Git worktree remove error: {res.stderr.strip()}"
    _run_git(["worktree", "prune"], cwd=cwd)
    return f"Removed worktree '{worktree_path}'."
