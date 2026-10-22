"""Orchestrator tools collection."""

from tools.file_tools import read_file, write_file, replace_file_content, list_directory
from tools.bash_tools import execute_command
from tools.git_tools import (
    git_status,
    git_diff,
    git_commit,
    git_create_branch,
    git_create_worktree,
    git_remove_worktree,
)
from tools.docker_tools import docker_exec
from tools.todo_tools import todo_write


def get_coder_tools():
    """Tools available to the Code Writer agent."""
    return [
        read_file,
        write_file,
        replace_file_content,
        list_directory,
        execute_command,
        docker_exec,
        git_diff,
        git_commit,
        todo_write,
    ]


def get_reviewer_tools():
    """Tools available to the Reviewer & QA agent."""
    return [
        read_file,
        list_directory,
        git_status,
        git_diff,
        docker_exec,
        execute_command,
    ]


def get_all_tools():
    """All tools available in the orchestrator system."""
    return [
        read_file,
        write_file,
        replace_file_content,
        list_directory,
        execute_command,
        git_status,
        git_diff,
        git_commit,
        git_create_branch,
        git_create_worktree,
        git_remove_worktree,
        docker_exec,
        todo_write,
    ]

