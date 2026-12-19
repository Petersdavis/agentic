"""Regression tests for gitignore handling in the repository scanner.

The scanner must honour ``.gitignore`` patterns the way git does: a leading
slash anchors a nested pattern to the directory that declares it, and ``**``
matches zero or more directories. Getting this wrong causes build output to be
ingested as if it were source.
"""

from __future__ import annotations

import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from repository_ingestion.scanner import scan_repository  # noqa: E402


def _write(path: Path, content: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _scanned_paths(root: Path) -> set[str]:
    _, files, _ = scan_repository(root)
    return {item.path for item in files}


def test_nested_gitignore_leading_slash_is_anchored_to_its_directory(tmp_path: Path) -> None:
    _write(tmp_path / ".gitignore")
    _write(tmp_path / "frontend" / ".gitignore", "/out/\n")
    _write(tmp_path / "frontend" / "out" / "index.html", "<html/>")
    _write(tmp_path / "frontend" / "src" / "app.tsx", "export default 1;")
    _write(tmp_path / "docs" / "out" / "keep.md", "# keep")

    scanned = _scanned_paths(tmp_path)

    assert "frontend/out/index.html" not in scanned
    assert "frontend/src/app.tsx" in scanned
    assert "docs/out/keep.md" in scanned


def test_nested_double_star_matches_zero_directories(tmp_path: Path) -> None:
    _write(tmp_path / ".gitignore")
    _write(tmp_path / "functions" / ".gitignore", "lib/**/*.js\n")
    _write(tmp_path / "functions" / "lib" / "index.js", "exports.a = 1;")
    _write(tmp_path / "functions" / "lib" / "nested" / "deep.js", "exports.b = 2;")
    _write(tmp_path / "functions" / "lib" / "README.md", "# compiled output")

    scanned = _scanned_paths(tmp_path)

    assert "functions/lib/index.js" not in scanned
    assert "functions/lib/nested/deep.js" not in scanned
    assert "functions/lib/README.md" in scanned


def test_root_double_star_prunes_nested_build_directories(tmp_path: Path) -> None:
    _write(tmp_path / ".gitignore", "packages/**/dist/\n")
    _write(tmp_path / "packages" / "dist" / "bundle.js", "x")
    _write(tmp_path / "packages" / "contact-rep" / "dist" / "bundle.js", "x")
    _write(tmp_path / "packages" / "contact-rep" / "src" / "index.ts", "x")

    scanned = _scanned_paths(tmp_path)

    assert "packages/dist/bundle.js" not in scanned
    assert "packages/contact-rep/dist/bundle.js" not in scanned
    assert "packages/contact-rep/src/index.ts" in scanned


def test_unscoped_nested_pattern_still_applies_below_its_directory(tmp_path: Path) -> None:
    _write(tmp_path / ".gitignore")
    _write(tmp_path / "frontend" / ".gitignore", "*.tsbuildinfo\n")
    _write(tmp_path / "frontend" / "tsconfig.tsbuildinfo", "{}")
    _write(tmp_path / "frontend" / "src" / "app.tsx", "export default 1;")

    scanned = _scanned_paths(tmp_path)

    assert "frontend/tsconfig.tsbuildinfo" not in scanned
    assert "frontend/src/app.tsx" in scanned
