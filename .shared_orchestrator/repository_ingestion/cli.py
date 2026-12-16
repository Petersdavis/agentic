"""Command-line entry point for the repository ingestion agent.

Usage::

    PYTHONPATH=.shared_orchestrator python -m repository_ingestion.cli \
        --root . --out /tmp/snapshot.json

    PYTHONPATH=.shared_orchestrator python -m repository_ingestion.cli \
        --root . --persist --db plan/orchestrator.db --project agentic
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser for the ingestion CLI."""
    parser = argparse.ArgumentParser(
        prog="repository_ingestion",
        description="Ingest a repository into orchestrator memory.",
    )
    parser.add_argument(
        "--root",
        default=".",
        help="Repository root to ingest (default: current directory).",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="Write the JSON snapshot to this path instead of stdout.",
    )
    parser.add_argument(
        "--persist",
        action="store_true",
        help="Persist the snapshot into the orchestrator memory store.",
    )
    parser.add_argument(
        "--db",
        default=None,
        help="SQLite database path used when --persist is set.",
    )
    parser.add_argument(
        "--project",
        default=None,
        help="Memory project name (defaults to the repository directory name).",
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

    from repository_ingestion.agent import RepositoryIngestionAgent
    from repository_ingestion.scanner import ScanConfig

    scan_config = ScanConfig()
    if args.max_file_bytes is not None:
        scan_config.max_file_bytes = int(args.max_file_bytes)

    memory = None
    if args.persist:
        from memory import MemorySubsystem

        memory = MemorySubsystem(db_path=args.db)

    agent = RepositoryIngestionAgent(
        memory_subsystem=memory,
        project=args.project,
        scan_config=scan_config,
        persist_memories=bool(args.persist),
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
            f"Ingested {stats['file_count']} file(s) and {stats['folder_count']} "
            f"folder(s) from {stats['root']}",
            file=sys.stderr,
        )
        if result.memory_ids:
            print(
                f"Persisted {len(result.memory_ids)} file memory record(s) "
                f"(summary memory: {result.summary_memory_id})",
                file=sys.stderr,
            )
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Console entry point wrapper around :func:`run`."""
    return run(argv)


if __name__ == "__main__":  # pragma: no cover - exercised via subprocess
    sys.exit(main())
