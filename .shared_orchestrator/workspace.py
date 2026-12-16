"""Ephemeral Git worktree and Docker container workspace lifecycle manager."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

from config import config
from tools.docker_tools import docker_exec


@dataclass
class EphemeralWorkspace:
    """Represents an isolated Git worktree and container mount configuration for a single task."""

    task_id: str
    repo_root: Path
    worktree_path: Path
    branch_name: str
    base_branch: str
    docker_image: str = "agentic-pdm:latest"
    container_mount_target: str = "/workspace"
    agents_md_path: Optional[Path] = None

    def get_volume_mount_arg(self) -> str:
        """Return the Docker -v volume mount specification for this worktree."""
        return f"{self.worktree_path.resolve()}:{self.container_mount_target}"


class WorkspaceManager:
    """Manages ephemeral Git worktrees, container mounting, and merge/teardown lifecycle."""

    def __init__(
        self,
        repo_root: str | Path,
        worktrees_dir: Optional[str | Path] = None,
        default_image: str = "agentic-pdm:latest",
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        if worktrees_dir is not None:
            self.worktrees_dir = Path(worktrees_dir).resolve()
        else:
            # Worktrees live *inside* the repository so that a single bind-mount of
            # the repo root (at its original absolute path) makes linked-worktree
            # gitdir pointers resolve identically inside and outside the container.
            self.worktrees_dir = self.repo_root / "worktrees"
        self.default_image = default_image
        self._ensure_git_repo()

    def _resolve_agents_md(self) -> Optional[Path]:
        """Resolve path to AGENTS.md for this workspace."""
        candidates = [
            self.repo_root / "AGENTS.md",
            self.repo_root.parent / "AGENTS.md",
            self.repo_root.parent.parent / "AGENTS.md",
            self.repo_root.parent.parent / "projects" / "AGENTS.md",
        ]
        for c in candidates:
            if c.is_file():
                return c.resolve()
        return None

    def _ensure_worktrees_excluded(self) -> None:
        """Ensure worktrees, .venv, and runtime SQLite files are listed in .git/info/exclude."""
        exclude_file = self.repo_root / ".git" / "info" / "exclude"
        if exclude_file.parent.is_dir():
            existing = exclude_file.read_text(encoding="utf-8") if exclude_file.exists() else ""
            lines = {line.strip() for line in existing.splitlines()}
            additions: List[str] = []
            if "/worktrees/" not in lines and "worktrees/" not in lines:
                additions.append("/worktrees/")
            if "/.venv/" not in lines and ".venv/" not in lines and ".venv" not in lines:
                additions.append(".venv/")
            for pattern in ("*.db", "*.db-wal", "*.db-shm", "*.sqlite", "*.sqlite3"):
                if pattern not in lines:
                    additions.append(pattern)
            if additions:
                prefix = "" if (not existing or existing.endswith("\n")) else "\n"
                with open(exclude_file, "a", encoding="utf-8") as f:
                    f.write(prefix + "\n".join(additions) + "\n")

    def _ensure_git_repo(self) -> None:
        """Ensure self.repo_root is an independent git repository with an initial commit."""
        git_dir = self.repo_root / ".git"
        if not git_dir.exists():
            self._run_git(["init", "-b", "main"], cwd=self.repo_root)
            self._run_git(["config", "user.name", "Agentic Orchestrator"], cwd=self.repo_root, check=False)
            self._run_git(["config", "user.email", "orchestrator@agentic.local"], cwd=self.repo_root, check=False)

        self._ensure_worktrees_excluded()

        # Check if HEAD exists (i.e. has at least one commit)
        head_check = self._run_git(["rev-parse", "--verify", "HEAD"], cwd=self.repo_root, check=False)
        if head_check.returncode != 0:
            status_res = self._run_git(["status", "--porcelain"], cwd=self.repo_root, check=False)
            if status_res.stdout.strip():
                self._run_git(["add", "-A"], cwd=self.repo_root, check=False)
                self._run_git(
                    ["commit", "-m", "chore: initial project repository commit"],
                    cwd=self.repo_root,
                    check=False,
                )
            else:
                self._run_git(
                    ["commit", "--allow-empty", "-m", "chore: initial empty commit"],
                    cwd=self.repo_root,
                    check=False,
                )

    def _run_git(
        self, args: List[str], cwd: Optional[Path] = None, check: bool = True
    ) -> subprocess.CompletedProcess:
        """Execute a git command in the specified directory."""
        target_cwd = cwd or self.repo_root
        return subprocess.run(
            ["git"] + args,
            cwd=str(target_cwd),
            capture_output=True,
            text=True,
            check=check,
        )

    def get_current_branch(self, cwd: Optional[Path] = None) -> str:
        """Return the active branch name of the repository."""
        res = self._run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=cwd)
        return res.stdout.strip()

    def provision(
        self,
        task_id: str,
        base_branch: Optional[str] = None,
        docker_image: Optional[str] = None,
    ) -> EphemeralWorkspace:
        """Provision a fresh ephemeral Git worktree on an isolated branch for a task.

        Args:
            task_id: Identifier of the task being executed.
            base_branch: Starting branch or ref for the worktree (defaults to current HEAD branch).
            docker_image: Container image to pair with this workspace.

        Returns:
            EphemeralWorkspace descriptor.
        """
        effective_base = base_branch or self.get_current_branch()
        branch_name = f"task/{task_id}"
        worktree_path = self.worktrees_dir / task_id
        image = docker_image or self.default_image

        # Clean up any leftover worktree or branch from a prior interrupted run
        if worktree_path.exists():
            self._run_git(
                ["worktree", "remove", "--force", str(worktree_path)], check=False
            )
            if worktree_path.exists():
                shutil.rmtree(worktree_path, ignore_errors=True)
        self._run_git(["worktree", "prune"], check=False)

        # Delete stale branch if it already exists
        branch_check = self._run_git(
            [" show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"]
            if False
            else ["show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"],
            check=False,
        )
        if branch_check.returncode == 0:
            self._run_git(["branch", "-D", branch_name], check=False)

        self.worktrees_dir.mkdir(parents=True, exist_ok=True)

        res = self._run_git(
            ["worktree", "add", "-b", branch_name, str(worktree_path), effective_base],
            check=False,
        )
        if res.returncode != 0:
            raise RuntimeError(
                f"Failed to provision git worktree for task '{task_id}': {res.stderr.strip()}"
            )

        agents_md = self._resolve_agents_md()
        return EphemeralWorkspace(
            task_id=task_id,
            repo_root=self.repo_root,
            worktree_path=worktree_path,
            branch_name=branch_name,
            base_branch=effective_base,
            docker_image=image,
            agents_md_path=agents_md,
        )

    def get_container_command_args(
        self,
        workspace: EphemeralWorkspace,
        command: str,
        env_vars: Optional[Dict[str, str]] = None,
    ) -> List[str]:
        """Build the Docker CLI command list.

        The whole repository is mounted at its original absolute host path so that
        linked-worktree gitdir pointers (``<repo>/.git/worktrees/<name>``) resolve
        identically inside the container. The container working directory is the
        worktree's absolute path. When a top-level ``.venv`` (or ``pyproject.toml``)
        exists in ``repo_root``, ``<repo_root>/.venv`` is also bind-mounted to
        ``<worktree>/.venv`` so packages are shared and hoisted across worktrees.
        """
        repo_root_path = self.repo_root.resolve()
        worktree_path = workspace.worktree_path.resolve()
        repo_root = str(repo_root_path)
        worktree = str(worktree_path)
        cmd: List[str] = [
            "docker",
            "run",
            "--rm",
            "-u",
            f"{os.getuid()}:{os.getgid()}",
            "-v",
            f"{repo_root}:{repo_root}",
        ]
        top_venv = repo_root_path / ".venv"
        has_python_env = top_venv.is_dir() or (repo_root_path / "pyproject.toml").is_file()
        if has_python_env and worktree_path != repo_root_path:
            top_venv.mkdir(exist_ok=True)
            if worktree_path.is_dir():
                (worktree_path / ".venv").mkdir(exist_ok=True)
            wt_venv = str(worktree_path / ".venv")
            cmd.extend(["-v", f"{top_venv}:{wt_venv}"])
        if workspace.agents_md_path and workspace.agents_md_path.exists():
            agents_md = str(workspace.agents_md_path.resolve())
            cmd.extend(["-v", f"{agents_md}:{agents_md}:ro"])
        cmd.extend([
            "-w",
            worktree,
        ])
        if has_python_env:
            active_venv = str((worktree_path if worktree_path != repo_root_path else repo_root_path) / ".venv")
            if (top_venv / "pyvenv.cfg").is_file():
                cmd.extend(["-e", f"VIRTUAL_ENV={active_venv}"])
            pythonpath_parts = [
                worktree,
                f"{active_venv}/lib/python3.14/site-packages",
                "/usr/local/lib/python3.14/site-packages",
            ]
            cmd.extend([
                "-e",
                f"PATH={active_venv}/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                "-e",
                f"PYTHONPATH={':'.join(pythonpath_parts)}",
            ])
        cmd.extend(config.get_docker_env_args())
        if env_vars:
            for k, v in env_vars.items():
                cmd.extend(["-e", f"{k}={v}"])
        cmd.extend([workspace.docker_image, "sh", "-c", command])
        return cmd

    def run_in_container(
        self,
        workspace: EphemeralWorkspace,
        command: str,
        env_vars: Optional[Dict[str, str]] = None,
        timeout: int = 300,
    ) -> str:
        """Execute a command inside the workspace's isolated Docker container."""
        return docker_exec.invoke(
            {
                "image": workspace.docker_image,
                "command": command,
                "workspace_path": str(workspace.worktree_path),
                "agents_md_path": str(workspace.agents_md_path) if workspace.agents_md_path else None,
                "env_vars": env_vars,
                "timeout": timeout,
                "repo_root": str(self.repo_root.resolve()),
            }
        )

    def commit_repo_changes(self, message: str) -> bool:
        """Stage and commit any pending changes in the base repository (excluding worktrees/).

        Returns True if a new commit was created, or False if the repository was already clean.
        """
        self._ensure_worktrees_excluded()
        status_res = self._run_git(
            ["status", "--porcelain", "--", ".", ":!worktrees"],
            cwd=self.repo_root,
            check=False,
        )
        if not status_res.stdout.strip():
            return False

        self._run_git(
            ["add", "-A", "--", ".", ":!worktrees"],
            cwd=self.repo_root,
            check=False,
        )
        diff_cached = self._run_git(
            ["diff", "--cached", "--quiet"], cwd=self.repo_root, check=False
        )
        if diff_cached.returncode == 0:
            return False

        commit_res = self._run_git(
            ["commit", "-m", message], cwd=self.repo_root, check=False
        )
        return commit_res.returncode == 0

    def ensure_worktree(self, workspace: EphemeralWorkspace) -> None:
        """Ensure the worktree directory exists on disk, re-attaching or creating the branch if needed."""
        if workspace.worktree_path.exists():
            return
        self._run_git(["worktree", "prune"], check=False)
        self.worktrees_dir.mkdir(parents=True, exist_ok=True)
        branch_check = self._run_git(
            ["show-ref", "--verify", "--quiet", f"refs/heads/{workspace.branch_name}"],
            check=False,
        )
        if branch_check.returncode == 0:
            res = self._run_git(
                ["worktree", "add", str(workspace.worktree_path), workspace.branch_name],
                check=False,
            )
        else:
            res = self._run_git(
                [
                    "worktree",
                    "add",
                    "-b",
                    workspace.branch_name,
                    str(workspace.worktree_path),
                    workspace.base_branch,
                ],
                check=False,
            )
        if res.returncode != 0:
            raise RuntimeError(
                f"Failed to restore git worktree for task '{workspace.task_id}': {res.stderr.strip()}"
            )

    def commit_worktree_changes(
        self, workspace: EphemeralWorkspace, message: str
    ) -> bool:
        """Stage and commit any uncommitted modifications inside the ephemeral worktree.

        Returns True if a new commit was created, or False if the worktree was already clean.
        """
        if not workspace.worktree_path.exists():
            return False

        status_res = self._run_git(
            ["status", "--porcelain"], cwd=workspace.worktree_path
        )
        if not status_res.stdout.strip():
            return False

        self._run_git(["add", "-A"], cwd=workspace.worktree_path)
        self._run_git(["commit", "-m", message], cwd=workspace.worktree_path)
        return True

    def preserve_branch(
        self, workspace: EphemeralWorkspace, target_branch: Optional[str] = None
    ) -> str:
        """Preserve current worktree state onto a persistent branch (e.g. circuit-breaker/<task_id>)."""
        target = target_branch or f"circuit-breaker/{workspace.task_id}"
        if workspace.worktree_path.exists():
            self.commit_worktree_changes(
                workspace,
                f"wip({workspace.task_id}): circuit breaker snapshot before abort",
            )
        res = self._run_git(
            ["branch", "-f", target, workspace.branch_name],
            check=False,
        )
        if res.returncode != 0:
            raise RuntimeError(
                f"Failed to create persistent branch '{target}': {res.stderr.strip()}"
            )
        return target

    def teardown(
        self, workspace: EphemeralWorkspace, delete_branch: bool = True
    ) -> None:
        """Cleanly remove the ephemeral worktree directory and optionally its branch."""
        if workspace.worktree_path.exists():
            self._run_git(
                ["worktree", "remove", "--force", str(workspace.worktree_path)],
                check=False,
            )
            if workspace.worktree_path.exists():
                shutil.rmtree(workspace.worktree_path, ignore_errors=True)

        self._run_git(["worktree", "prune"], check=False)

        if delete_branch:
            self._run_git(["branch", "-D", workspace.branch_name], check=False)

    def merge_and_teardown(
        self,
        workspace: EphemeralWorkspace,
        commit_message: Optional[str] = None,
        delete_branch: bool = True,
    ) -> str:
        """Merge approved changes from the ephemeral worktree into base_branch and tear down.

        Args:
            workspace: The EphemeralWorkspace to merge and clean up.
            commit_message: Optional commit message if uncommitted work remains in the worktree.
            delete_branch: Whether to delete the task feature branch after merging.

        Returns:
            Summary message of the merge and teardown operation.
        """
        result = self.merge_and_teardown_result(
            workspace,
            commit_message=commit_message,
            delete_branch=delete_branch,
        )
        return str(result.get("summary") or "")

    def merge_and_teardown_result(
        self,
        workspace: EphemeralWorkspace,
        commit_message: Optional[str] = None,
        delete_branch: bool = True,
    ) -> Dict[str, Any]:
        """Merge approved changes and return structured merge metadata.

        The structured result is consumed by the reviewer so the post-merge
        memory agent can summarize the merged diff, changed files, and commit
        SHA.  ``merge_and_teardown`` remains the backwards-compatible string
        wrapper for existing callers.
        """
        if workspace.worktree_path.exists() and commit_message:
            self.commit_worktree_changes(workspace, commit_message)

        # Ensure base repository is on the target base_branch
        current_branch = self.get_current_branch()
        if current_branch != workspace.base_branch:
            checkout_res = self._run_git(
                ["checkout", workspace.base_branch], check=False
            )
            if checkout_res.returncode != 0:
                raise RuntimeError(
                    f"Failed to checkout base branch '{workspace.base_branch}': "
                    f"{checkout_res.stderr.strip()}"
                )

        # Commit any orchestrator-side updates (e.g. logs or reports) on base_branch
        # so git merge never aborts due to local uncommitted changes.
        self.commit_repo_changes(
            f"chore(plan): pre-merge state for '{workspace.task_id}'"
        )

        pre_merge_res = self._run_git(["rev-parse", "HEAD"], check=False)
        pre_merge_sha = pre_merge_res.stdout.strip() if pre_merge_res.returncode == 0 else ""

        # Merge the task branch into base_branch before tearing down the worktree
        # so that if the merge fails, the worktree remains intact for retries.
        merge_res = self._run_git(
            [
                "merge",
                "--no-ff",
                "-X",
                "ours",
                "-m",
                f"Merge {workspace.branch_name} into {workspace.base_branch}",
                workspace.branch_name,
            ],
            check=False,
        )
        if merge_res.returncode != 0:
            self._run_git(["merge", "--abort"], check=False)
            raise RuntimeError(
                f"Failed to merge branch '{workspace.branch_name}' into "
                f"'{workspace.base_branch}': {merge_res.stderr.strip()}"
            )

        merge_sha_res = self._run_git(["rev-parse", "HEAD"], check=False)
        merge_commit_sha = merge_sha_res.stdout.strip() if merge_sha_res.returncode == 0 else ""

        diff_range = f"{pre_merge_sha}..HEAD" if pre_merge_sha else "HEAD^..HEAD"
        merged_diff_res = self._run_git(["diff", diff_range], check=False)
        merged_diff = merged_diff_res.stdout if merged_diff_res.returncode == 0 else ""

        files_res = self._run_git(["diff", "--name-only", diff_range], check=False)
        merged_files = [
            line.strip()
            for line in (files_res.stdout if files_res.returncode == 0 else "").splitlines()
            if line.strip()
        ]

        # Remove the worktree and branch only after merge succeeded
        self.teardown(workspace, delete_branch=delete_branch)

        summary = (
            f"Merged '{workspace.branch_name}' into '{workspace.base_branch}' "
            f"and removed worktree '{workspace.worktree_path}'."
        )
        return {
            "summary": summary,
            "merge_commit_sha": merge_commit_sha,
            "merged_diff": merged_diff,
            "merged_files": merged_files,
            "base_branch": workspace.base_branch,
            "branch_name": workspace.branch_name,
        }

