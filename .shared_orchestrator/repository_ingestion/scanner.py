"""Repository walking, ignore rules, and language detection for ingestion.

The scanner is deliberately dependency-free: it walks the filesystem with
``os.walk``, applies a small set of default ignore rules (VCS metadata, virtual
environments, caches, build output), and classifies each file by extension.
"""

from __future__ import annotations

import fnmatch
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Sequence, Tuple


#: Directory names that are never descended into.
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

#: Glob patterns for files that are never ingested.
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

#: Extension -> language identifier.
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

#: Filenames (no extension) -> language identifier.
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
    """Files larger than this are recorded as skipped (never read)."""

    max_files: Optional[int] = None
    """Optional hard cap on the number of ingested files."""

    follow_symlinks: bool = False
    extra_ignored_dirs: Sequence[str] = field(default_factory=tuple)
    extra_ignored_files: Sequence[str] = field(default_factory=tuple)

    def all_ignored_dirs(self) -> Tuple[str, ...]:
        """Return the effective directory ignore list."""
        return tuple(self.ignored_dirs) + tuple(self.extra_ignored_dirs)

    def all_ignored_files(self) -> Tuple[str, ...]:
        """Return the effective file ignore glob list."""
        return tuple(self.ignored_files) + tuple(self.extra_ignored_files)


@dataclass
class ScannedFile:
    """A file discovered by the scanner, before content analysis."""

    path: str
    """Repository-relative POSIX path."""

    absolute_path: Path
    size_bytes: int
    language: str


@dataclass
class ScannedFolder:
    """A directory discovered by the scanner."""

    path: str
    """Repository-relative POSIX path (``""`` for the repository root)."""

    absolute_path: Path


def detect_language(path: str | Path) -> str:
    """Return the language identifier for ``path`` based on name/extension."""
    candidate = Path(str(path))
    name = candidate.name
    if name in FILENAME_LANGUAGE_MAP:
        return FILENAME_LANGUAGE_MAP[name]
    suffix = candidate.suffix.lower()
    if suffix in EXTENSION_LANGUAGE_MAP:
        return EXTENSION_LANGUAGE_MAP[suffix]
    # Extension-less files (Dockerfile.dev, Makefile.am, ...) fall back to a
    # prefix match against the well-known filename table.
    for known_name, language in FILENAME_LANGUAGE_MAP.items():
        if name.startswith(known_name):
            return language
    return "text"


def is_ignored_dir(name: str, config: Optional[ScanConfig] = None) -> bool:
    """Return True when a directory name matches the ignore rules."""
    cfg = config or ScanConfig()
    return name in set(cfg.all_ignored_dirs())


def is_ignored_file(name: str, config: Optional[ScanConfig] = None) -> bool:
    """Return True when a file name matches the ignore glob rules."""
    cfg = config or ScanConfig()
    return any(fnmatch.fnmatch(name, pattern) for pattern in cfg.all_ignored_files())


def _relative_posix(path: Path, root: Path) -> str:
    """Return ``path`` relative to ``root`` as a POSIX string (``""`` for root)."""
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
    """Walk ``root`` and return ``(folders, files, skipped_paths)``.

    ``skipped_paths`` contains repository-relative paths that were ignored or
    exceeded :attr:`ScanConfig.max_file_bytes`.
    """
    cfg = config or ScanConfig()
    root_path = Path(root).resolve()
    if not root_path.is_dir():
        raise NotADirectoryError(f"Repository root is not a directory: {root_path}")

    folders: List[ScannedFolder] = [ScannedFolder(path="", absolute_path=root_path)]
    files: List[ScannedFile] = []
    skipped: List[str] = []

    for dirpath, dirnames, filenames in os.walk(
        root_path, followlinks=cfg.follow_symlinks
    ):
        current = Path(dirpath)
        # Prune ignored directories in-place so os.walk never descends into them.
        kept_dirs: List[str] = []
        for dirname in sorted(dirnames):
            if is_ignored_dir(dirname, cfg):
                skipped.append(_relative_posix(current / dirname, root_path))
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
                # A git worktree stores `.git` as a *file*; treat VCS metadata
                # names as ignored regardless of whether they are files or dirs.
                skipped.append(relative)
                continue
            if is_ignored_file(filename, cfg):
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
