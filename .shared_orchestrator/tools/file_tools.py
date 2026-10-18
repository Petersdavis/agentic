"""File operations tools for LangGraph agent workers."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional
from langchain_core.tools import tool


@tool
def read_file(path: str, start_line: Optional[int] = None, end_line: Optional[int] = None) -> str:
    """Read contents of a file from disk with optional 1-indexed line range.
    
    Args:
        path: Path to the file.
        start_line: Optional 1-indexed start line (inclusive).
        end_line: Optional 1-indexed end line (inclusive).
    """
    p = Path(path)
    if not p.exists():
        return f"Error: File '{path}' does not exist."
    if not p.is_file():
        return f"Error: '{path}' is not a file."

    try:
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        
        if start_line is not None or end_line is not None:
            start = max(1, start_line or 1) - 1
            end = min(len(lines), end_line or len(lines))
            selected = lines[start:end]
            return "".join(selected)
        return "".join(lines)
    except Exception as e:
        return f"Error reading file '{path}': {str(e)}"


@tool
def write_file(path: str, content: str, overwrite: bool = True) -> str:
    """Create or overwrite a file with given content, ensuring parent directories exist.
    
    Args:
        path: Destination file path.
        content: Code or text to write.
        overwrite: Set to True to allow overwriting existing files.
    """
    p = Path(path)
    if p.exists() and not overwrite:
        return f"Error: File '{path}' already exists and overwrite is set to False."

    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = p.with_suffix(p.suffix + ".tmp")
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp_path, p)
        return f"Successfully wrote {len(content)} characters to '{path}'."
    except Exception as e:
        return f"Error writing file '{path}': {str(e)}"


@tool
def replace_file_content(path: str, target_content: str, replacement_content: str) -> str:
    """Replace an exact substring within a file atomically.
    
    Args:
        path: Target file path.
        target_content: Exact text substring to be replaced.
        replacement_content: Replacement text.
    """
    p = Path(path)
    if not p.exists():
        return f"Error: File '{path}' does not exist."

    try:
        with open(p, "r", encoding="utf-8") as f:
            content = f.read()

        count = content.count(target_content)
        if count == 0:
            return f"Error: target_content not found in '{path}'."
        if count > 1:
            return f"Error: target_content occurred {count} times in '{path}'. Must be unique."

        new_content = content.replace(target_content, replacement_content, 1)
        tmp_path = p.with_suffix(p.suffix + ".tmp")
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(new_content)
        os.replace(tmp_path, p)
        return f"Successfully updated '{path}'."
    except Exception as e:
        return f"Error replacing content in '{path}': {str(e)}"


@tool
def list_directory(path: str = ".", recursive: bool = False, max_depth: int = 2) -> str:
    """List directory entries.
    
    Args:
        path: Root directory to list.
        recursive: Whether to list recursively up to max_depth.
        max_depth: Depth limit for recursive listing.
    """
    p = Path(path)
    if not p.exists():
        return f"Error: Path '{path}' does not exist."
    if not p.is_dir():
        return f"Error: Path '{path}' is not a directory."

    entries = []
    if not recursive:
        for item in sorted(p.iterdir()):
            suffix = "/" if item.is_dir() else ""
            entries.append(f"{item.name}{suffix}")
    else:
        for root, dirs, files in os.walk(p):
            rel_root = Path(root).relative_to(p)
            depth = len(rel_root.parts)
            if depth >= max_depth:
                dirs.clear()
            for d in sorted(dirs):
                entries.append(str(rel_root / d) + "/")
            for file in sorted(files):
                entries.append(str(rel_root / file))

    return "\n".join(entries) if entries else "(empty directory)"
