"""Tests for the primary SQLite store, schema versioning, constraints, and persistence."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import tempfile
from pathlib import Path

import pytest

from graph import OrchestratorEngine
from store import (
    BUILTIN_MIGRATIONS,
    OrchestratorStore,
    SchemaMigration,
    SchemaMigrationError,
    bootstrap_store,
    pack_f32_vector,
    unpack_f32_vector,
)


def test_deterministic_first_run_bootstrap_and_schema_layout(tmp_path: Path):
    db_file = tmp_path / "nested" / "plan" / "orchestrator.db"
    assert not db_file.exists()

    store = bootstrap_store(db_path=db_file)
    assert db_file.exists()
    assert store.get_schema_version() >= 1

    tables = set(store.list_tables())
    expected_tables = {
        "schema_migrations",
        "memories",
        "memory_embeddings",
        "memory_provenance",
        "memory_update_lineage",
    }
    assert expected_tables.issubset(tables)

    indexes = set(store.list_indexes())
    expected_indexes = {
        "idx_memories_project_status",
        "idx_memories_category",
        "idx_memories_updated_at",
        "idx_memory_embeddings_memory_id",
        "idx_memory_embeddings_model",
        "idx_memory_provenance_memory_id",
        "idx_memory_provenance_project_task",
        "idx_memory_lineage_memory_version",
        "idx_memory_lineage_parent_id",
    }
    assert expected_indexes.issubset(indexes)

    # Verify WAL journal mode and foreign key enforcement on file-backed DB
    with store.connection() as conn:
        journal = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        fk_enabled = conn.execute("PRAGMA foreign_keys;").fetchone()[0]
        assert str(journal).lower() == "wal"
        assert int(fk_enabled) == 1

    # Re-bootstrapping on an existing DB is idempotent and deterministic
    applied_before = store.list_applied_migrations()
    store_second = bootstrap_store(db_path=db_file)
    applied_after = store_second.list_applied_migrations()
    assert applied_before == applied_after


def test_memory_persistence_embeddings_provenance_and_lineage(tmp_path: Path):
    store = OrchestratorStore(db_path=tmp_path / "test_store.db")

    emb_v1 = [0.25, -0.5, 0.75, 0.125]
    created = store.create_memory(
        "Pytest must target ./tests explicitly so subproject suites under projects/ are excluded.",
        memory_id="mem-pytest-target",
        project="agentic",
        scope="project",
        category="convention",
        summary="Run pytest targeting ./tests explicitly",
        tags=["pytest", "testing"],
        metadata={"confidence": 0.95},
        embedding=emb_v1,
        model_name="intfloat/e5-base-v2",
        quantization="int8",
        provenance={
            "source_type": "worker_log",
            "project": "agentic",
            "task_id": "orchestrator-sqlite-store-setup",
            "attempt": 1,
            "log_stream": "worker.log",
            "raw_excerpt": "[MEMORY] Run pdm run pytest ./tests",
        },
        reason="Captured worker test execution discovery",
    )

    assert created["id"] == "mem-pytest-target"
    assert created["version"] == 1
    assert created["status"] == "active"
    assert created["tags"] == ["pytest", "testing"]
    assert created["metadata"] == {"confidence": 0.95}

    # Validate embedding roundtrip
    emb_rec = store.get_embedding("mem-pytest-target", model_name="intfloat/e5-base-v2")
    assert emb_rec is not None
    assert emb_rec["dimensions"] == 4
    assert emb_rec["quantization"] == "int8"
    assert pytest.approx(emb_rec["vector"], rel=1e-6) == emb_v1

    # Update memory and confirm version + lineage + provenance update
    emb_v2 = [0.3, -0.4, 0.8, 0.1]
    updated = store.update_memory(
        "mem-pytest-target",
        content="Always run `pdm run pytest ./tests` from root to avoid collecting subproject tests.",
        tags=["pytest", "pdm", "testing"],
        embedding=emb_v2,
        provenance={
            "source_type": "reviewer_feedback",
            "project": "agentic",
            "task_id": "orchestrator-memory-integration",
            "attempt": 2,
            "log_stream": "orchestrator.log",
            "raw_excerpt": "Refined command to include pdm run prefix.",
        },
        reason="Merged clearer command invocation from reviewer",
        similarity_score=0.91,
    )
    assert updated["version"] == 2
    assert "pdm run pytest ./tests" in updated["content"]
    assert updated["tags"] == ["pytest", "pdm", "testing"]

    provenance = store.get_provenance("mem-pytest-target")
    assert len(provenance) == 2
    assert provenance[0]["source_type"] == "worker_log"
    assert provenance[1]["source_type"] == "reviewer_feedback"

    lineage = store.get_lineage("mem-pytest-target")
    assert len(lineage) == 2
    assert lineage[0]["operation"] == "create"
    assert lineage[0]["previous_version"] is None
    assert lineage[0]["new_version"] == 1
    assert lineage[1]["operation"] == "update"
    assert lineage[1]["previous_version"] == 1
    assert lineage[1]["new_version"] == 2
    assert pytest.approx(lineage[1]["similarity_score"], rel=1e-6) == 0.91

    # List filtering
    matches = store.list_memories(project="agentic", category="convention")
    assert len(matches) == 1
    assert matches[0]["id"] == "mem-pytest-target"
    assert store.list_memories(project="other-project") == []


def test_constraints_and_foreign_key_cascades(tmp_path: Path):
    store = OrchestratorStore(db_path=tmp_path / "constraints.db")

    # Invalid category CHECK constraint
    with pytest.raises(sqlite3.IntegrityError):
        store.create_memory("Invalid category", category="not-a-category")

    # Invalid scope CHECK constraint
    with pytest.raises(sqlite3.IntegrityError):
        store.create_memory("Invalid scope", scope="universe")

    # Empty content CHECK constraint
    with pytest.raises(sqlite3.IntegrityError):
        store.create_memory("   ")

    # Vector dimension mismatch CHECK constraint in SQL
    parent = store.create_memory("Parent memory", memory_id="mem-parent")
    child = store.create_memory(
        "Child memory",
        memory_id="mem-child",
        parent_memory_id=parent["id"],
        embedding=[1.0, 0.0],
    )
    assert child["id"] == "mem-child"

    with store.connection() as conn:
        bad_blob, _ = pack_f32_vector([1.0, 2.0])
        with pytest.raises(sqlite3.IntegrityError):
            with conn:
                conn.execute(
                    """
                    INSERT INTO memory_embeddings (
                        memory_id, model_name, quantization, dimensions, vector_blob, vector_norm
                    ) VALUES (?, 'bad-model', 'int8', 8, ?, 1.0);
                    """,
                    ("mem-parent", bad_blob),
                )

    # Deleting parent cascades to parent's lineage/embeddings and sets parent_memory_id NULL on child lineage
    assert store.delete_memory("mem-parent") is True
    assert store.get_memory("mem-parent") is None
    assert store.get_lineage("mem-parent") == []

    child_lineage = store.get_lineage("mem-child")
    assert len(child_lineage) == 1
    assert child_lineage[0]["parent_memory_id"] is None

    # Deleting child cascades to embeddings and provenance
    store.add_provenance("mem-child", source_type="manual", raw_excerpt="note")
    assert store.delete_memory("mem-child") is True
    assert store.get_embedding("mem-child") is None
    assert store.get_provenance("mem-child") == []


def test_migration_versioning_checksum_and_rollback(tmp_path: Path):
    db_file = tmp_path / "migrations.db"
    v1 = BUILTIN_MIGRATIONS[0]
    v2 = SchemaMigration(
        version=2,
        name="002_test_extra_table",
        sql="CREATE TABLE test_extra (id INTEGER PRIMARY KEY, label TEXT NOT NULL) STRICT;",
    )

    # Bootstrap with v1 only
    store_v1 = OrchestratorStore(db_path=db_file, migrations=[v1])
    assert store_v1.get_schema_version() == 1
    assert "test_extra" not in store_v1.list_tables()

    # Upgrade to v2 seamlessly
    store_v2 = OrchestratorStore(db_path=db_file, migrations=[v1, v2])
    assert store_v2.get_schema_version() == 2
    assert "test_extra" in store_v2.list_tables()

    # Checksum tampering on already-applied migration raises SchemaMigrationError
    tampered_v2 = SchemaMigration(
        version=2,
        name="002_test_extra_table",
        sql="CREATE TABLE test_extra (id INTEGER PRIMARY KEY, label TEXT) STRICT;",
    )
    with pytest.raises(SchemaMigrationError, match="checksum mismatch"):
        OrchestratorStore(db_path=db_file, migrations=[v1, tampered_v2])

    # Failing v3 migration rolls back cleanly without advancing schema_version
    broken_v3 = SchemaMigration(
        version=3,
        name="003_broken_migration",
        sql="""
        CREATE TABLE partial_table (id INTEGER PRIMARY KEY) STRICT;
        THIS IS INVALID SQL SYNTAX;
        """,
    )
    with pytest.raises(SchemaMigrationError):
        OrchestratorStore(db_path=db_file, migrations=[v1, v2, broken_v3])

    store_recovered = OrchestratorStore(db_path=db_file, migrations=[v1, v2])
    assert store_recovered.get_schema_version() == 2
    assert "partial_table" not in store_recovered.list_tables()


def test_orchestrator_engine_bootstraps_store():
    cache_root = Path.home() / ".cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache_root) as tmpdir:
        repo_dir = Path(tmpdir) / "repo"
        repo_dir.mkdir()
        subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "agent@example.com"], cwd=repo_dir, check=True)
        subprocess.run(["git", "config", "user.name", "Test Agent"], cwd=repo_dir, check=True)
        (repo_dir / "README.md").write_text("# Test\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)

        plan_dir = repo_dir / "plan"
        plan_dir.mkdir()
        progress_file = plan_dir / "progress.json"
        progress_file.write_text(json.dumps({"tasks": []}), encoding="utf-8")

        engine = OrchestratorEngine(repo_root=repo_dir, progress_file=progress_file)
        assert isinstance(engine.store, OrchestratorStore)
        assert (plan_dir / "orchestrator.db").exists()
        assert engine.store.get_schema_version() >= 1


def test_vector_pack_unpack_helpers():
    vec = [0.0, -1.5, 3.25, 42.0]
    blob, norm = pack_f32_vector(vec)
    assert len(blob) == 16
    assert norm > 0
    unpacked = unpack_f32_vector(blob)
    assert pytest.approx(unpacked, rel=1e-6) == vec

    with pytest.raises(ValueError):
        pack_f32_vector([])
    with pytest.raises(ValueError):
        unpack_f32_vector(b"abc")
