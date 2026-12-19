"""Recursive repository scanning with ``.gitignore`` support.

The scanner only touches the filesystem: no LLM calls, no persistence. It
returns deterministic, path-sorted folder and file lists, applying:

* built-in default ignore rules (VCS metadata, caches, virtual envs, build
  output, binaries, lockfiles and logs),
* ``.gitignore`` patterns from the repository root and nested directories,
* size limits (oversized files are reported as skipped, never read).
"""

from __future__ import annotations

import fnmatch
import os
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Sequence, Tuple

DEFAULT_IGNORED_DIRS: Tuple[str, ...] = (
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".idea",
    ".vscode",
    "dist",
    "build",
    ".pdm-build",
    ".cache",
    "target",
    ".next",
    ".nuxt",
    "coverage",
    "htmlcov",
)

DEFAULT_IGNORED_FILES: Tuple[str, ...] = (
    "*.pyc",
    "*.pyo",
    "*.pyd",
    "*.so",
    "*.dylib",
    "*.dll",
    "*.o",
    "*.a",
    "*.class",
    "*.jar",
    "*.zip",
    "*.tar",
    "*.gz",
    "*.bz2",
    "*.xz",
    "*.7z",
    "*.png",
    "*.jpg",
    "*.jpeg",
    "*.gif",
    "*.bmp",
    "*.ico",
    "*.webp",
    "*.pdf",
    "*.woff",
    "*.woff2",
    "*.ttf",
    "*.eot",
    "*.mp3",
    "*.mp4",
    "*.mov",
    "*.avi",
    "*.db",
    "*.db-wal",
    "*.db-shm",
    "*.sqlite",
    "*.sqlite3",
    "*.lock",
    "*.log",
    "*.min.js",
    "*.min.css",
    "*.map",
    ".DS_Store",
    "Thumbs.db",
)

EXTENSION_LANGUAGE_MAP: Dict[str, str] = {
    ".py": "python",
    ".pyi": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".rs": "rust",
    ".go": "go",
    ".java": "java",
    ".c": "c",
    ".h": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".hh": "cpp",
    ".cs": "csharp",
    ".rb": "ruby",
    ".php": "php",
    ".sh": "shell",
    ".bash": "shell",
    ".zsh": "shell",
    ".sql": "sql",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".json": "json",
    ".jsonc": "json",
    ".toml": "toml",
    ".ini": "toml",
    ".cfg": "toml",
    ".md": "markdown",
    ".markdown": "markdown",
    ".rst": "markdown",
    ".txt": "text",
}

FILENAME_LANGUAGE_MAP: Dict[str, str] = {
    "Dockerfile": "shell",
    "Makefile": "shell",
    "Justfile": "shell",
    "Procfile": "shell",
    "Gemfile": "ruby",
    "Rakefile": "ruby",
    "Cargo.toml": "toml",
    "pyproject.toml": "toml",
    "package.json": "json",
    "tsconfig.json": "json",
    "AGENTS.md": "markdown",
    "README.md": "markdown",
}


@dataclass
class ScanConfig:
    """Configuration for a repository scan."""

    ignored_dirs: Sequence[str] = DEFAULT_IGNORED_DIRS
    ignored_files: Sequence[str] = DEFAULT_IGNORED_FILES
    max_file_bytes: int = 1_000_000
    max_file_lines: int = 2_000
    max_files_per_folder: int = 35
    max_files: Optional[int] = None
    follow_symlinks: bool = False
    respect_gitignore: bool = True
    extra_ignored_dirs: Sequence[str] = field(default_factory=tuple)
    extra_ignored_files: Sequence[str] = field(default_factory=tuple)

    def all_ignored_dirs(self) -> Tuple[str, ...]:
        return tuple(self.ignored_dirs) + tuple(self.extra_ignored_dirs)

    def all_ignored_files(self) -> Tuple[str, ...]:
        return tuple(self.ignored_files) + tuple(self.extra_ignored_files)


@dataclass
class ScannedFile:
    """A file discovered by the scanner, before content analysis."""

    path: str
    absolute_path: Path
    size_bytes: int
    language: str


@dataclass
class ScannedFolder:
    """A directory discovered by the scanner."""

    path: str
    absolute_path: Path


class GitIgnoreMatcher:
    """Small ``.gitignore``-style matcher collected per directory.

    Patterns are matched against repository-relative POSIX paths. Negation
    rules (``!pattern``) are honored in declaration order.
    """

    def __init__(self, patterns: Optional[Sequence[str]] = None) -> None:
        self._patterns: List[Tuple[str, bool, bool]] = []
        for pattern in patterns or []:
            self._add(pattern)

    def _add(self, raw_pattern: str) -> None:
        pattern = raw_pattern.strip()
        if not pattern or pattern.startswith("#"):
            return
        negated = pattern.startswith("!")
        if negated:
            pattern = pattern[1:].strip()
        if not pattern:
            return
        dir_only = pattern.endswith("/")
        if dir_only:
            pattern = pattern.rstrip("/")
        self._patterns.append((pattern, negated, dir_only))

    def extend_from_directory(self, directory: Path, root: Path) -> None:
        """Collect patterns from ``<directory>/.gitignore`` when present."""
        gitignore = directory / ".gitignore"
        if not gitignore.is_file():
            return
        try:
            content = gitignore.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        prefix = _relative_posix(directory, root)
        for line in content.splitlines():
            cleaned = line.strip()
            if cleaned and not cleaned.startswith("#") and not cleaned.startswith("!"):
                if prefix and "/" in cleaned:
                    # A nested pattern containing a slash is anchored to its own
                    # directory; drop the leading slash so the prefixed pattern
                    # does not collapse into an unmatchable double slash.
                    self._add(f"{prefix}/{cleaned.lstrip('/')}")
                    continue
            self._add(cleaned)

    @staticmethod
    def _matches(pattern: str, relative_path: str, name: str) -> bool:
        """Match a pattern against a repo-relative path using gitignore rules."""
        if "/" not in pattern:
            return fnmatch.fnmatch(name, pattern) or fnmatch.fnmatch(
                relative_path, pattern
            )
        trimmed = pattern.lstrip("/")
        return bool(_gitignore_regex(trimmed).match(relative_path)) or bool(
            _gitignore_regex(f"**/{trimmed}").match(relative_path)
        )

    def is_ignored(self, relative_path: str, *, is_dir: bool) -> bool:
        ignored = False
        name = relative_path.rsplit("/", 1)[-1]
        for pattern, negated, dir_only in self._patterns:
            if dir_only and not is_dir:
                continue
            if self._matches(pattern, relative_path, name):
                ignored = not negated
        return ignored


@lru_cache(maxsize=1024)
def _gitignore_regex(pattern: str) -> "re.Pattern[str]":
    """Compile a ``.gitignore`` pattern with git-compatible wildcard semantics.

    Unlike :mod:`fnmatch`, ``*`` must not cross ``/`` while ``**`` may, and a
    ``**/`` segment may match zero directories so that ``lib/**/*.js`` also
    matches ``lib/index.js``.
    """
    parts: List[str] = ["^"]
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "*":
            if pattern.startswith("**", index):
                index += 2
                if index < len(pattern) and pattern[index] == "/":
                    index += 1
                    parts.append("(?:.*/)?")
                else:
                    parts.append(".*")
                continue
            parts.append("[^/]*")
        elif char == "?":
            parts.append("[^/]")
        else:
            parts.append(re.escape(char))
        index += 1
    parts.append("$")
    return re.compile("".join(parts))


def detect_language(path: str | Path) -> str:
    """Return the language identifier for ``path`` based on name/extension."""
    candidate = Path(str(path))
    name = candidate.name
    if name in FILENAME_LANGUAGE_MAP:
        return FILENAME_LANGUAGE_MAP[name]
    suffix = candidate.suffix.lower()
    if suffix in EXTENSION_LANGUAGE_MAP:
        return EXTENSION_LANGUAGE_MAP[suffix]
    for known_name, language in FILENAME_LANGUAGE_MAP.items():
        if name.startswith(known_name):
            return language
    return "text"


def is_ignored_dir(name: str, config: Optional[ScanConfig] = None) -> bool:
    cfg = config or ScanConfig()
    return name in set(cfg.all_ignored_dirs())


def is_ignored_file(name: str, config: Optional[ScanConfig] = None) -> bool:
    cfg = config or ScanConfig()
    return any(
        fnmatch.fnmatch(name, pattern) for pattern in cfg.all_ignored_files()
    )


def _relative_posix(path: Path, root: Path) -> str:
    try:
        relative = path.relative_to(root)
    except ValueError:
        return path.as_posix()
    text = relative.as_posix()
    return "" if text == "." else text


def scan_repository(
    root: str | Path,
    config: Optional[ScanConfig] = None,
) -> Tuple[List[ScannedFolder], List[ScannedFile], List[str]]:
    """Walk ``root`` returning ``(folders, files, skipped_paths)``."""
    cfg = config or ScanConfig()
    root_path = Path(root).expanduser().resolve()
    if not root_path.is_dir():
        raise NotADirectoryError(f"Repository root is not a directory: {root_path}")

    folders: List[ScannedFolder] = [
        ScannedFolder(path="", absolute_path=root_path)
    ]
    files: List[ScannedFile] = []
    skipped: List[str] = []

    gitignore = GitIgnoreMatcher()
    if cfg.respect_gitignore:
        gitignore.extend_from_directory(root_path, root_path)

    for dirpath, dirnames, filenames in os.walk(
        root_path, followlinks=cfg.follow_symlinks
    ):
        current = Path(dirpath)
        current_relative = _relative_posix(current, root_path)
        if current_relative and cfg.respect_gitignore:
            gitignore.extend_from_directory(current, root_path)

        kept_dirs: List[str] = []
        for dirname in sorted(dirnames):
            child = current / dirname
            relative = _relative_posix(child, root_path)
            if is_ignored_dir(dirname, cfg):
                skipped.append(relative)
                continue
            if cfg.respect_gitignore and gitignore.is_ignored(
                relative, is_dir=True
            ):
                skipped.append(relative)
                continue
            kept_dirs.append(dirname)
        dirnames[:] = kept_dirs

        for dirname in kept_dirs:
            child = current / dirname
            folders.append(
                ScannedFolder(
                    path=_relative_posix(child, root_path),
                    absolute_path=child,
                )
            )

        for filename in sorted(filenames):
            absolute = current / filename
            relative = _relative_posix(absolute, root_path)
            if absolute.is_symlink() and not cfg.follow_symlinks:
                skipped.append(relative)
                continue
            if filename in set(cfg.all_ignored_dirs()):
                skipped.append(relative)
                continue
            if is_ignored_file(filename, cfg):
                skipped.append(relative)
                continue
            if cfg.respect_gitignore and gitignore.is_ignored(
                relative, is_dir=False
            ):
                skipped.append(relative)
                continue
            try:
                size = absolute.stat().st_size
            except OSError:
                skipped.append(relative)
                continue
            if size > cfg.max_file_bytes:
                skipped.append(relative)
                continue
            files.append(
                ScannedFile(
                    path=relative,
                    absolute_path=absolute,
                    size_bytes=size,
                    language=detect_language(absolute),
                )
            )
            if cfg.max_files is not None and len(files) >= cfg.max_files:
                break
        if cfg.max_files is not None and len(files) >= cfg.max_files:
            break

    folders.sort(key=lambda folder: folder.path)
    files.sort(key=lambda item: item.path)
    skipped.sort()
    return folders, files, skipped


def iter_repository_files(
    root: str | Path,
    config: Optional[ScanConfig] = None,
) -> Iterator[ScannedFile]:
    """Yield every ingestible file under ``root``."""
    _, files, _ = scan_repository(root, config)
    yield from files
