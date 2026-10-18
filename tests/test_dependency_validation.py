"""Tests for dependency graph validation and repair in plan_manager."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / ".shared_orchestrator"))

from plan_manager import (  # noqa: E402
    _resolve_dependency,
    validate_and_repair_dependencies,
)


def _write_plan(tmp_path: Path, tasks: list) -> Path:
    p = tmp_path / "progress.json"
    p.write_text(json.dumps({"project": "test", "tasks": tasks}, indent=2))
    return p


def _task(tid, deps=None, status="pending"):
    return {
        "id": tid,
        "title": tid,
        "status": status,
        "requirements": ["do the thing"],
        "context": ["src/**"],
        "depends_on": deps or [],
    }


def test_clean_plan_reports_ok(tmp_path):
    p = _write_plan(
        tmp_path,
        [
            _task("a", status="done"),
            _task("b", deps=["a"]),
        ],
    )
    report = validate_and_repair_dependencies(p)
    assert report["ok"] is True
    assert report["repaired"] is False


def test_duplicate_ids_removed(tmp_path):
    p = _write_plan(
        tmp_path,
        [
            _task("a", status="done"),
            _task("b", deps=["a"]),
            _task("b", deps=["b"]),
        ],
    )
    report = validate_and_repair_dependencies(p)
    assert report["repaired"] is True
    assert report["duplicates_removed"] == ["b"]

    data = json.loads(p.read_text())
    ids = [t["id"] for t in data["tasks"]]
    assert ids == ["a", "b"]


def test_self_dependency_removed(tmp_path):
    p = _write_plan(tmp_path, [_task("a", deps=["a"])])
    report = validate_and_repair_dependencies(p)
    assert report["repaired"] is True
    assert report["self_deps_removed"] == ["a"]

    data = json.loads(p.read_text())
    assert data["tasks"][0]["depends_on"] == []


def test_stale_dependency_remapped(tmp_path):
    p = _write_plan(
        tmp_path,
        [
            _task("domain-data-model-definition", status="done"),
            _task("storage-layer-schema-definition", deps=["domain-data-model-database"]),
        ],
    )
    report = validate_and_repair_dependencies(p)
    assert report["repaired"] is True
    assert report["deps_remapped"] == [
        {
            "task": "storage-layer-schema-definition",
            "from": "domain-data-model-database",
            "to": "domain-data-model-definition",
        }
    ]

    data = json.loads(p.read_text())
    schema = next(t for t in data["tasks"] if t["id"] == "storage-layer-schema-definition")
    assert schema["depends_on"] == ["domain-data-model-definition"]


def test_unresolvable_dependency_dropped(tmp_path):
    p = _write_plan(
        tmp_path,
        [
            _task("privacy-permission-validation", deps=["testing-device-matrix"]),
        ],
    )
    report = validate_and_repair_dependencies(p)
    assert report["repaired"] is True
    assert report["deps_dropped"] == [
        {"task": "privacy-permission-validation", "dep": "testing-device-matrix"}
    ]

    data = json.loads(p.read_text())
    assert data["tasks"][0]["depends_on"] == []


def test_cycle_broken(tmp_path):
    p = _write_plan(
        tmp_path,
        [
            _task("a", deps=["b"]),
            _task("b", deps=["a"]),
        ],
    )
    report = validate_and_repair_dependencies(p)
    assert report["repaired"] is True
    assert len(report["cycles_broken"]) == 1

    # Graph must be acyclic after repair
    data = json.loads(p.read_text())
    deps = {t["id"]: t["depends_on"] for t in data["tasks"]}
    assert not (deps["a"] == ["b"] and deps["b"] == ["a"])


def test_resolve_dependency_exact_and_case_insensitive():
    ids = ["alpha-task", "beta-task"]
    by = {i: {} for i in ids}
    assert _resolve_dependency("alpha-task", ids, by) == "alpha-task"
    assert _resolve_dependency("ALPHA-TASK", ids, by) == "alpha-task"


def test_resolve_dependency_ambiguous_returns_none():
    ids = ["build-signing", "build-release"]
    by = {i: {} for i in ids}
    # "build" alone is ambiguous between the two
    assert _resolve_dependency("build", ids, by) is None


def test_missing_file_is_noop(tmp_path):
    report = validate_and_repair_dependencies(tmp_path / "nope.json")
    assert report["ok"] is True
    assert report["repaired"] is False
