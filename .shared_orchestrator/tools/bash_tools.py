"""Shell execution tools for LangGraph agents."""

from __future__ import annotations

import os
import subprocess
from typing import Optional
from langchain_core.tools import tool


@tool
def execute_command(command: str, cwd: Optional[str] = None, timeout: int = 300) -> str:
    """Execute a bash command with timeout and return output.
    
    Args:
        command: Exact shell command line to run.
        cwd: Working directory for execution (defaults to current dir).
        timeout: Maximum seconds to wait before terminating.
    """
    effective_cwd = cwd or os.getcwd()
    try:
        res = subprocess.run(
            command,
            shell=True,
            cwd=effective_cwd,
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
        return "\n\n".join(out)
    except subprocess.TimeoutExpired:
        return f"Error: Command timed out after {timeout} seconds."
    except Exception as e:
        return f"Error executing command: {str(e)}"
