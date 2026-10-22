import os
import tempfile
import pytest
from tools.file_tools import read_file, write_file, replace_file_content, list_directory
from tools.bash_tools import execute_command
from tools.git_tools import git_status, git_diff
from tools.docker_tools import docker_exec
from tools.todo_tools import todo_write
from tools import get_coder_tools, get_reviewer_tools


def test_file_tools():
    with tempfile.TemporaryDirectory() as tmpdir:
        test_file = os.path.join(tmpdir, "subdir", "sample.txt")
        
        # Test write_file
        res = write_file.invoke({"path": test_file, "content": "Line 1\nLine 2\nLine 3\n"})
        assert "Successfully wrote" in res
        
        # Test read_file full
        content = read_file.invoke({"path": test_file})
        assert content == "Line 1\nLine 2\nLine 3\n"
        
        # Test read_file slice
        slice_content = read_file.invoke({"path": test_file, "start_line": 2, "end_line": 2})
        assert slice_content == "Line 2\n"
        
        # Test replace_file_content
        res_replace = replace_file_content.invoke({
            "path": test_file,
            "target_content": "Line 2",
            "replacement_content": "Modified Line 2"
        })
        assert "Successfully updated" in res_replace
        assert "Modified Line 2" in read_file.invoke({"path": test_file})
        
        # Test list_directory
        listing = list_directory.invoke({"path": tmpdir, "recursive": True})
        assert "subdir/sample.txt" in listing or "sample.txt" in listing


def test_bash_tools():
    out = execute_command.invoke({"command": "echo 'hello world'"})
    assert "hello world" in out
    assert "EXIT CODE: 0" in out


def test_git_tools():
    status = git_status.invoke({})
    assert isinstance(status, str)
    diff = git_diff.invoke({})
    assert isinstance(diff, str)


def test_docker_tools():
    with tempfile.TemporaryDirectory() as tmpdir:
        out = docker_exec.invoke({
            "image": "agentic-pdm:latest",
            "command": "python -c 'print(10 + 20)'",
            "workspace_path": tmpdir,
        })
        assert "30" in out
        assert "EXIT CODE: 0" in out


def test_role_toolsets():
    coder_tools = get_coder_tools()
    reviewer_tools = get_reviewer_tools()
    assert len(coder_tools) >= 5
    assert len(reviewer_tools) >= 4
    coder_tool_names = {t.name for t in coder_tools}
    assert "todo_write" in coder_tool_names


def test_todo_write_tool():
    out = todo_write.invoke({
        "todos": [
            {"id": "1", "content": "Stub vector field API", "status": "completed"},
            {"id": "2", "content": "Implement fitting and inference functions", "status": "in_progress"},
            {"id": "3", "content": "Write unit tests and review requirements", "status": "pending"},
        ]
    })
    assert "Current Todo List:" in out
    assert "[x] (completed) Stub vector field API" in out
    assert "[~] (in_progress) Implement fitting and inference functions" in out
    assert "[ ] (pending) Write unit tests and review requirements" in out
    assert "1 completed, 1 in_progress, 1 pending (total 3)" in out

