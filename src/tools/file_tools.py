"""Repository file tools exposed to the master agent.

All paths are resolved relative to the repository root and confined to it.
Writes under ``projects/**`` are rejected because the orchestrator owns project
file mutations.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Iterator, List, Optional

from langchain_core.tools import BaseTool, tool

REPO_ROOT = Path(__file__).resolve().parents[2]

_IGNORED_DIRS = frozenset(
    {".git", ".venv", "__pycache__", ".pytest_cache", "node_modules"}
)
_MAX_LIST_ENTRIES = 200
_MAX_READ_LINES = 400
_MAX_SEARCH_MATCHES = 50
_MAX_SEARCH_FILE_BYTES = 1_000_000

_READ_FILE_DESCRIPTION = (
    "Read a UTF-8 text file inside the repository. Paths are relative to the "
    "repository root; absolute paths inside the repository are also accepted. "
    "Optionally pass start_line and end_line (1-based, inclusive) to read a "
    f"slice. At most {_MAX_READ_LINES} lines are returned per call."
)
_LIST_FILES_DESCRIPTION = (
    "List files and directories under a repository path. Set recursive=True to "
    "walk subdirectories (skipping .git, .venv, caches, and node_modules)."
)
_SEARCH_TEXT_DESCRIPTION = (
    "Search repository text files with a regular expression. Returns "
    "path:line: matching text for up to max_matches matches."
)
_WRITE_FILE_DESCRIPTION = (
    "Write a UTF-8 text file inside the repository, creating parent "
    "directories as needed. Writes under projects/** are forbidden because the "
    "orchestrator owns project file changes."
)


def _resolve(root: Path, raw_path: str) -> Path:
    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    resolved = candidate.resolve()
    if resolved != root and root not in resolved.parents:
        raise ValueError(f"path '{raw_path}' is outside the repository root")
    return resolved


def _display(root: Path, path: Path) -> str:
    try:
        return str(path.relative_to(root))
    except ValueError:
        return str(path)


def _iter_entries(base: Path, recursive: bool) -> Iterator[Path]:
    if not recursive:
        for entry in sorted(
            base.iterdir(), key=lambda item: (not item.is_dir(), item.name.lower())
        ):
            if entry.is_dir() and entry.name in _IGNORED_DIRS:
                continue
            yield entry
        return
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(name for name in dirnames if name not in _IGNORED_DIRS)
        current = Path(dirpath)
        for name in dirnames:
            yield current / name
        for name in sorted(filenames):
            yield current / name


def _iter_files(base: Path) -> Iterator[Path]:
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(name for name in dirnames if name not in _IGNORED_DIRS)
        current = Path(dirpath)
        for name in sorted(filenames):
            yield current / name


def _read_file(
    root: Path,
    path: str,
    start_line: int = 1,
    end_line: Optional[int] = None,
) -> str:
    try:
        target = _resolve(root, path)
    except ValueError as exc:
        return f"error: {exc}"
    if not target.exists():
        return f"error: file not found: {path}"
    if target.is_dir():
        return f"error: '{path}' is a directory; use the list_files tool"

    start = max(int(start_line or 1), 1)
    cap = start + _MAX_READ_LINES - 1
    stop = max(int(end_line), start) if end_line is not None else cap
    stop = min(stop, cap)

    rendered: List[str] = []
    has_more = False
    try:
        with target.open("r", encoding="utf-8", errors="replace") as handle:
            for number, line in enumerate(handle, 1):
                if number < start:
                    continue
                if number > stop:
                    has_more = True
                    break
                rendered.append(f"{number:>5} | {line.rstrip(chr(13) + chr(10))}")
    except OSError as exc:
        return f"error: cannot read {path}: {exc}"

    if not rendered:
        return (
            f"{_display(root, target)} has no content at line {start} or later."
        )

    footer = ""
    if has_more:
        footer = f"\n... more lines exist; pass start_line={stop + 1} to continue"
    return f"{_display(root, target)}\n" + "\n".join(rendered) + footer


def _list_files(root: Path, path: str = ".", recursive: bool = False) -> str:
    try:
        base = _resolve(root, path)
    except ValueError as exc:
        return f"error: {exc}"
    if not base.exists():
        return f"error: path not found: {path}"
    if base.is_file():
        return _display(root, base)

    entries: List[str] = []
    truncated = False
    for entry in _iter_entries(base, bool(recursive)):
        if len(entries) >= _MAX_LIST_ENTRIES:
            truncated = True
            break
        relative = _display(root, entry)
        entries.append(relative + ("/" if entry.is_dir() else ""))

    if not entries:
        return f"{_display(root, base)} is empty."
    suffix = (
        f"\n... (list truncated to {_MAX_LIST_ENTRIES} entries)"
        if truncated
        else ""
    )
    return "\n".join(entries) + suffix


def _search_text(
    root: Path,
    pattern: str,
    path: str = ".",
    max_matches: int = _MAX_SEARCH_MATCHES,
) -> str:
    try:
        regex = re.compile(pattern)
    except re.error as exc:
        return f"error: invalid regular expression: {exc}"
    try:
        base = _resolve(root, path)
    except ValueError as exc:
        return f"error: {exc}"
    if not base.exists():
        return f"error: path not found: {path}"

    limit = max(1, min(int(max_matches or _MAX_SEARCH_MATCHES), _MAX_SEARCH_MATCHES))
    files = [base] if base.is_file() else list(_iter_files(base))
    matches: List[str] = []
    for file in files:
        if len(matches) >= limit:
            break
        try:
            if file.stat().st_size > _MAX_SEARCH_FILE_BYTES:
                continue
            text = file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if "\x00" in text:
            continue
        for number, line in enumerate(text.splitlines(), 1):
            if regex.search(line):
                matches.append(
                    f"{_display(root, file)}:{number}: {line.strip()[:200]}"
                )
                if len(matches) >= limit:
                    break

    if not matches:
        return f"no matches for {pattern!r} under {_display(root, base)}"
    suffix = (
        f"\n... (stopped at {limit} matches)" if len(matches) >= limit else ""
    )
    return "\n".join(matches) + suffix


def _write_file(root: Path, path: str, content: str) -> str:
    try:
        target = _resolve(root, path)
    except ValueError as exc:
        return f"error: {exc}"
    try:
        relative = target.relative_to(root)
    except ValueError:
        return "error: path is outside the repository root"
    if relative.parts and relative.parts[0] == "projects":
        return (
            "error: writes under projects/** are owned by the orchestrator; "
            "use /run or /execute to modify project files"
        )
    if relative.parts and relative.parts[0] == ".git":
        return "error: writes inside .git are not allowed"

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    except OSError as exc:
        return f"error: cannot write {path}: {exc}"
    return f"wrote {len(content)} character(s) to {_display(root, target)}"


def build_file_tools(*, root: Optional[Path] = None) -> List[BaseTool]:
    """Build repository file tools bound to ``root``."""

    resolved_root = Path(root or REPO_ROOT).resolve()

    @tool("read_file", description=_READ_FILE_DESCRIPTION)
    def read_file(
        path: str,
        start_line: int = 1,
        end_line: Optional[int] = None,
    ) -> str:
        return _read_file(resolved_root, path, start_line, end_line)

    @tool("list_files", description=_LIST_FILES_DESCRIPTION)
    def list_files(path: str = ".", recursive: bool = False) -> str:
        return _list_files(resolved_root, path, recursive)

    @tool("search_text", description=_SEARCH_TEXT_DESCRIPTION)
    def search_text(
        pattern: str,
        path: str = ".",
        max_matches: int = _MAX_SEARCH_MATCHES,
    ) -> str:
        return _search_text(resolved_root, pattern, path, max_matches)

    @tool("write_file", description=_WRITE_FILE_DESCRIPTION)
    def write_file(path: str, content: str) -> str:
        return _write_file(resolved_root, path, content)

    return [read_file, list_files, search_text, write_file]
