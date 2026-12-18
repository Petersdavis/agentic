"""Cosine-similarity adjacency benchmark for repository file memories.

Quantifies how mutually adjacent the active ``file``/``folder`` memory
embeddings in the SQLite store are:

* pairwise cosine similarity distribution across all memory pairs
* per-memory nearest-neighbour similarity distribution
* graph density, mean degree, components, and isolated nodes at thresholds
* within-type and cross-type similarity segments
* the most similar memory pairs for manual inspection

Usage::

    pdm run python benchmark/memory_adjacency.py
    pdm run python benchmark/memory_adjacency.py --json-out benchmark/memory_adjacency.json
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Optional, Sequence

import numpy as np

_SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from storage.sqlite import resolve_db_path, unpack_f32_vector  # noqa: E402

_DEFAULT_MEMORY_TYPES = ("file", "folder")
_DEFAULT_THRESHOLDS = (0.5, 0.6, 0.7, 0.8, 0.9)
_PERCENTILES = (5, 25, 50, 75, 90, 95, 99)

__all__ = ["main", "run"]


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="memory_adjacency",
        description="Quantify cosine-similarity adjacency among stored memory embeddings.",
    )
    parser.add_argument("--db", default=None, help="SQLite database path.")
    parser.add_argument(
        "--project",
        default=None,
        help="Project to include; defaults to all projects.",
    )
    parser.add_argument(
        "--memory-types",
        nargs="+",
        default=list(_DEFAULT_MEMORY_TYPES),
        help="Memory types to include (default: file folder).",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Embedding model to use; defaults to the most common stored model.",
    )
    parser.add_argument(
        "--thresholds",
        nargs="+",
        type=float,
        default=list(_DEFAULT_THRESHOLDS),
        help="Cosine thresholds for graph adjacency metrics.",
    )
    parser.add_argument(
        "--top",
        type=int,
        default=10,
        help="Number of most similar pairs to list.",
    )
    parser.add_argument(
        "--json-out",
        default=None,
        help="Write the full report as JSON to this path.",
    )
    return parser


def _load_embedding_rows(
    db_path: str | Path,
    *,
    project: Optional[str],
    memory_types: Sequence[str],
) -> list[dict[str, Any]]:
    placeholders = ", ".join("?" for _ in memory_types)
    clauses = ["m.status = 'active'", f"m.memory_type IN ({placeholders})"]
    params: list[Any] = list(memory_types)
    if project:
        clauses.append("m.project = ?")
        params.append(project)
    sql = (
        "SELECT m.id AS memory_id, m.memory_type, m.project, m.summary, "
        "m.metadata_json, e.model_name, e.dimensions, e.vector_blob "
        "FROM memories AS m "
        "JOIN memory_embeddings AS e ON e.memory_id = m.id "
        f"WHERE {' AND '.join(clauses)} "
        "ORDER BY m.id ASC, e.model_name ASC;"
    )
    connection = sqlite3.connect(str(db_path))
    try:
        connection.execute("PRAGMA query_only = ON;")
        connection.row_factory = sqlite3.Row
        return [dict(row) for row in connection.execute(sql, params).fetchall()]
    finally:
        connection.close()


def _select_model(
    rows: Sequence[dict[str, Any]], requested: Optional[str]
) -> tuple[str, dict[str, int], int, list[dict[str, Any]]]:
    counts = Counter(str(row["model_name"]) for row in rows)
    available = dict(sorted(counts.items()))
    if requested is not None:
        if requested not in counts:
            raise ValueError(
                f"Embedding model {requested!r} not found; available: {sorted(counts)}"
            )
        chosen = requested
    else:
        chosen = max(counts.items(), key=lambda item: (item[1], item[0]))[0]
    selected = [row for row in rows if str(row["model_name"]) == chosen]
    dimensions = {int(row["dimensions"]) for row in selected}
    if len(dimensions) != 1:
        raise ValueError(
            f"Embedding model {chosen!r} has inconsistent dimensions: {sorted(dimensions)}"
        )
    return chosen, available, int(next(iter(dimensions))), selected


def _label(row: dict[str, Any]) -> str:
    try:
        metadata = json.loads(row.get("metadata_json") or "{}")
    except (TypeError, ValueError):
        metadata = {}
    path = metadata.get("path") if isinstance(metadata, dict) else None
    return str(path) if path else str(row.get("summary") or row["memory_id"])


def _cosine_matrix(vectors: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(vectors, axis=1)
    safe_norms = np.where(norms > 0.0, norms, 1.0)
    normalized = vectors / safe_norms[:, None]
    return np.clip(normalized @ normalized.T, -1.0, 1.0)


def _describe(values: np.ndarray) -> dict[str, float | int]:
    if values.size == 0:
        return {"count": 0}
    quantiles = np.percentile(values, _PERCENTILES)
    return {
        "count": int(values.size),
        "mean": float(values.mean()),
        "std": float(values.std()),
        "min": float(values.min()),
        "p05": float(quantiles[0]),
        "p25": float(quantiles[1]),
        "median": float(quantiles[2]),
        "p75": float(quantiles[3]),
        "p90": float(quantiles[4]),
        "p95": float(quantiles[5]),
        "p99": float(quantiles[6]),
        "max": float(values.max()),
    }


def _nearest_neighbors(similarity: np.ndarray) -> np.ndarray:
    masked = similarity.copy()
    np.fill_diagonal(masked, -np.inf)
    indices = masked.argmax(axis=1)
    return masked[np.arange(masked.shape[0]), indices]


def _component_sizes(adjacency: np.ndarray) -> tuple[int, int]:
    node_count = adjacency.shape[0]
    visited = np.zeros(node_count, dtype=bool)
    component_count = 0
    largest = 0
    for start in range(node_count):
        if visited[start]:
            continue
        component_count += 1
        stack = [start]
        visited[start] = True
        size = 0
        while stack:
            node = stack.pop()
            size += 1
            neighbors = np.flatnonzero(adjacency[node] & ~visited)
            visited[neighbors] = True
            stack.extend(neighbors.tolist())
        largest = max(largest, size)
    return component_count, largest


def _graph_metrics(similarity: np.ndarray, threshold: float) -> dict[str, Any]:
    adjacency = similarity >= threshold
    np.fill_diagonal(adjacency, False)
    node_count = adjacency.shape[0]
    total_pairs = node_count * (node_count - 1) // 2
    edges = int(np.count_nonzero(np.triu(adjacency, k=1)))
    degrees = adjacency.sum(axis=1)
    components, largest = _component_sizes(adjacency)
    return {
        "threshold": float(threshold),
        "edges": edges,
        "density": float(edges / total_pairs) if total_pairs else 0.0,
        "mean_degree": float(degrees.mean()),
        "isolated_memories": int(np.count_nonzero(degrees == 0)),
        "components": components,
        "largest_component": largest,
    }


def _group_stats(
    similarity: np.ndarray, memory_types: Sequence[str]
) -> dict[str, dict[str, Any]]:
    kinds = sorted(set(memory_types))
    indices_by_kind = {
        kind: [index for index, value in enumerate(memory_types) if value == kind]
        for kind in kinds
    }
    within: dict[str, Any] = {}
    for kind in kinds:
        indices = indices_by_kind[kind]
        if len(indices) < 2:
            continue
        block = similarity[np.ix_(indices, indices)]
        within[kind] = _describe(block[np.triu_indices(len(indices), k=1)])
    between: dict[str, Any] = {}
    for position, first in enumerate(kinds):
        for second in kinds[position + 1 :]:
            first_indices = indices_by_kind[first]
            second_indices = indices_by_kind[second]
            if not first_indices or not second_indices:
                continue
            block = similarity[np.ix_(first_indices, second_indices)]
            between[f"{first}_to_{second}"] = _describe(block.ravel())
    return {"within": within, "between": between}


def _top_pairs(
    similarity: np.ndarray, rows: Sequence[dict[str, Any]], limit: int
) -> list[dict[str, Any]]:
    node_count = similarity.shape[0]
    if limit <= 0 or node_count < 2:
        return []
    upper = np.triu_indices(node_count, k=1)
    values = similarity[upper]
    order = np.argsort(values)[::-1][:limit]
    pairs: list[dict[str, Any]] = []
    for rank, position in enumerate(order, start=1):
        first_index = int(upper[0][position])
        second_index = int(upper[1][position])
        pairs.append(
            {
                "rank": rank,
                "similarity": float(values[position]),
                "memory_a": _pair_side(rows[first_index]),
                "memory_b": _pair_side(rows[second_index]),
            }
        )
    return pairs


def _pair_side(row: dict[str, Any]) -> dict[str, str]:
    return {
        "memory_id": str(row["memory_id"]),
        "memory_type": str(row["memory_type"]),
        "label": _label(row),
    }


def _build_report(
    rows: Sequence[dict[str, Any]],
    similarity: np.ndarray,
    *,
    thresholds: Sequence[float],
    top: int,
) -> dict[str, Any]:
    node_count = similarity.shape[0]
    pairwise = similarity[np.triu_indices(node_count, k=1)]
    memory_types = [str(row["memory_type"]) for row in rows]
    return {
        "memory_count": node_count,
        "pair_count": int(pairwise.size),
        "memory_types": dict(sorted(Counter(memory_types).items())),
        "projects": dict(
            sorted(Counter(str(row["project"]) for row in rows).items())
        ),
        "cosine_similarity": {
            "pairwise": _describe(pairwise),
            "nearest_neighbor": _describe(_nearest_neighbors(similarity)),
        },
        "adjacency_by_threshold": [
            _graph_metrics(similarity, threshold) for threshold in thresholds
        ],
        "segments": _group_stats(similarity, memory_types),
        "top_pairs": _top_pairs(similarity, rows, top),
    }


def _format_report(report: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append("Memory adjacency benchmark")
    lines.append("=========================")
    lines.append(f"database:   {report['database']}")
    lines.append(f"project:    {report['project'] or '(all)'}")
    lines.append(f"model:      {report['model']} ({report['dimensions']} dims)")
    type_summary = ", ".join(
        f"{name}={count}" for name, count in report["memory_types"].items()
    )
    lines.append(f"memories:   {report['memory_count']} ({type_summary})")
    lines.append(f"pairs:      {report['pair_count']}")
    lines.append("")

    lines.append("Cosine similarity")
    lines.append("-----------------")
    for key, label in (
        ("pairwise", "pairwise"),
        ("nearest_neighbor", "nearest neighbor"),
    ):
        stats = report["cosine_similarity"][key]
        if stats.get("count", 0) == 0:
            lines.append(f"{label:<17} (insufficient data)")
            continue
        lines.append(
            f"{label:<17} mean={stats['mean']:.4f}  std={stats['std']:.4f}  "
            f"min={stats['min']:.4f}  p05={stats['p05']:.4f}  "
            f"median={stats['median']:.4f}  p95={stats['p95']:.4f}  "
            f"max={stats['max']:.4f}"
        )
    lines.append("")

    lines.append("Adjacency by threshold")
    lines.append("----------------------")
    lines.append(
        f"{'threshold':>9}  {'edges':>7}  {'density':>8}  "
        f"{'mean_deg':>8}  {'isolated':>8}  {'components':>10}  {'largest':>7}"
    )
    for entry in report["adjacency_by_threshold"]:
        lines.append(
            f"{entry['threshold']:>9.2f}  {entry['edges']:>7d}  "
            f"{entry['density']:>8.4f}  {entry['mean_degree']:>8.2f}  "
            f"{entry['isolated_memories']:>8d}  {entry['components']:>10d}  "
            f"{entry['largest_component']:>7d}"
        )
    lines.append("")

    segments = report["segments"]
    if segments["within"] or segments["between"]:
        lines.append("Segments (mean cosine)")
        lines.append("----------------------")
        for name, stats in segments["within"].items():
            lines.append(
                f"within {name:<10} mean={stats['mean']:.4f}  "
                f"median={stats['median']:.4f}  max={stats['max']:.4f}"
            )
        for name, stats in segments["between"].items():
            lines.append(
                f"{name:<17} mean={stats['mean']:.4f}  "
                f"median={stats['median']:.4f}  max={stats['max']:.4f}"
            )
        lines.append("")

    top_pairs = report["top_pairs"]
    if top_pairs:
        lines.append("Top similar pairs")
        lines.append("-----------------")
        for pair in top_pairs:
            lines.append(
                f"{pair['rank']:>3d}. {pair['similarity']:.4f}  "
                f"{pair['memory_a']['label']}  <->  {pair['memory_b']['label']}"
            )
        lines.append("")

    return "\n".join(lines).rstrip()


def run(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    db_path = resolve_db_path(args.db)
    if str(db_path) != ":memory:" and not Path(db_path).exists():
        print(f"Database not found: {db_path}", file=sys.stderr)
        return 1

    rows = _load_embedding_rows(
        db_path,
        project=args.project,
        memory_types=list(args.memory_types),
    )
    if not rows:
        print("No active memories with embeddings matched the filters.", file=sys.stderr)
        return 1

    try:
        model_name, available_models, dimensions, selected = _select_model(
            rows, args.model
        )
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 2
    if len(selected) < 2:
        print("Need at least two memories with embeddings for adjacency.", file=sys.stderr)
        return 1

    vectors = np.asarray(
        [unpack_f32_vector(row["vector_blob"]) for row in selected],
        dtype=np.float64,
    )
    similarity = _cosine_matrix(vectors)
    report: dict[str, Any] = {
        "database": str(db_path),
        "project": args.project,
        "model": model_name,
        "available_models": available_models,
        "dimensions": dimensions,
    }
    report.update(
        _build_report(
            selected,
            similarity,
            thresholds=args.thresholds,
            top=args.top,
        )
    )
    print(_format_report(report))

    if args.json_out:
        output_path = Path(args.json_out)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            json.dumps(report, indent=2) + "\n", encoding="utf-8"
        )
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    return run(argv)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
