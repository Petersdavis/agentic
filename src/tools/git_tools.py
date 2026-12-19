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


@tool
def git_merge(
    branch: str,
    base_branch: str = "main",
    message: Optional[str] = None,
    cwd: Optional[str] = None,
) -> str:
    """Merge a task branch into the base branch and report the merge commit.

    Args:
        branch: Branch to merge.
        base_branch: Branch to merge into.
        message: Commit message for the merge commit.
        cwd: Repository working directory.
    """
    source = str(branch or "").strip()
    target = str(base_branch or "main").strip()
    if not source:
        return "Git error: branch is required."
    if not target:
        return "Git error: base_branch is required."

    verify = _run_git(["rev-parse", "--verify", source], cwd=cwd)
    if verify.returncode != 0:
        return f"Git error: branch '{source}' not found: {verify.stderr.strip()}"

    current = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=cwd)
    if current.returncode != 0:
        return f"Git error: {current.stderr.strip()}"
    if current.stdout.strip() != target:
        checkout = _run_git(["checkout", target], cwd=cwd)
        if checkout.returncode != 0:
            return f"Git checkout error: {checkout.stderr.strip()}"

    merge_message = message or f"Merge {source} into {target}"
    merged = _run_git(
        ["merge", "--no-ff", "-m", merge_message, source], cwd=cwd, timeout=120
    )
    if merged.returncode != 0:
        _run_git(["merge", "--abort"], cwd=cwd)
        detail = merged.stderr.strip() or merged.stdout.strip()
        return f"Git merge error: {detail}"

    sha = _run_git(["rev-parse", "HEAD"], cwd=cwd).stdout.strip()
    files = _run_git(["diff", "--name-only", "HEAD^1", "HEAD"], cwd=cwd).stdout.strip()
    lines = [
        f"Merged '{source}' into '{target}'.",
        f"merge_commit: {sha}",
    ]
    if files:
        lines.append("changed_files:")
        lines.extend(f"  {name}" for name in files.splitlines() if name.strip())
    return "\n".join(lines)


@tool
def git_delete_branch(
    branch: str, cwd: Optional[str] = None, force: bool = False
) -> str:
    """Delete a local branch after it has been merged.

    Args:
        branch: Branch to delete.
        cwd: Repository working directory.
        force: Use -D instead of -d when the branch is not fully merged.
    """
    name = str(branch or "").strip()
    if not name:
        return "Git error: branch is required."
    flag = "-D" if force else "-d"
    res = _run_git(["branch", flag, name], cwd=cwd)
    if res.returncode != 0:
        return f"Git branch error: {res.stderr.strip()}"
    return f"Deleted branch '{name}'."
