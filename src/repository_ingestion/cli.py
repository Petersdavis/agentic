"""Command-line entry point for deterministic repository snapshot ingestion.

Usage::

    pdm run python -m repository_ingestion.cli --root . --out snapshot.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional, Sequence

from repository_ingestion.agent import RepositoryIngestionAgent
from repository_ingestion.scanner import ScanConfig


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="repository_ingestion",
        description="Scan a repository into a deterministic ingestion snapshot.",
    )
    parser.add_argument("--root", default=".", help="Repository root to scan.")
    parser.add_argument(
        "--out",
        default=None,
        help="Write the JSON snapshot to this path instead of stdout.",
    )
    parser.add_argument(
        "--project", default="default", help="Project name for the snapshot."
    )
    parser.add_argument(
        "--max-file-bytes",
        type=int,
        default=None,
        help="Skip files larger than this many bytes.",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress the human-readable summary on stderr.",
    )
    return parser


def run(argv: Optional[Sequence[str]] = None) -> int:
    """Execute the CLI and return a process exit code."""
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    scan_config = ScanConfig()
    if args.max_file_bytes is not None:
        scan_config.max_file_bytes = int(args.max_file_bytes)

    agent = RepositoryIngestionAgent(
        project=args.project, scan_config=scan_config
    )
    result = agent.ingest(args.root, project=args.project)
    payload = json.dumps(result.snapshot.to_dict(), indent=2, sort_keys=True)
    if args.out:
        Path(args.out).write_text(payload + "\n", encoding="utf-8")
    else:
        print(payload)

    if not args.quiet:
        stats = result.snapshot.stats()
        print(
            f"Scanned {stats['file_count']} file(s) and "
            f"{stats['folder_count']} folder(s) from {stats['root']}",
            file=sys.stderr,
        )
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    return run(argv)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
