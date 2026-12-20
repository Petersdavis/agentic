"""Tests for the float32 embedding quantization migration (schema version 4)."""

from __future__ import annotations

import sqlite3
import struct
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from storage.migrations import BUILTIN_MIGRATIONS, apply_pending_migrations  # noqa: E402
from storage.memory_store import (  # noqa: E402
    DEFAULT_EMBEDDING_QUANTIZATION,
    MemoryStore,
)
from storage.sqlite import SqliteStore  # noqa: E402


def _connection_at_version(version: int) -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON;")
    apply_pending_migrations(
        connection,
        [m for m in BUILTIN_MIGRATIONS if m.version <= version],
    )
    return connection


def test_migration_relabels_int8_embeddings_as_float32() -> None:
    connection = _connection_at_version(3)
    connection.execute(
        "INSERT INTO memories (id, project, content) VALUES ('m1', 'p', 'hello')"
    )
    connection.execute(
        "INSERT INTO memory_embeddings "
        "(memory_id, model_name, quantization, dimensions, vector_blob) "
        "VALUES ('m1', 'Qwen3-Embedding-0.6B', 'int8', 2, ?)",
        (struct.pack("<2f", 0.6, 0.8),),
    )
    connection.commit()

    apply_pending_migrations(connection, BUILTIN_MIGRATIONS)

    row = connection.execute(
        "SELECT quantization, dimensions, vector_blob FROM memory_embeddings"
    ).fetchone()
    assert row["quantization"] == "float32"
    assert row["dimensions"] == 2
    values = struct.unpack("<2f", row["vector_blob"])
    assert values[0] == pytest.approx(0.6, abs=1e-6)
    assert values[1] == pytest.approx(0.8, abs=1e-6)


def test_migrated_table_defaults_to_float32_and_keeps_indexes() -> None:
    connection = _connection_at_version(3)
    apply_pending_migrations(connection, BUILTIN_MIGRATIONS)

    ddl = connection.execute(
        "SELECT sql FROM sqlite_master WHERE name='memory_embeddings'"
    ).fetchone()[0]
    assert "DEFAULT 'float32'" in ddl

    indexes = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='index' AND tbl_name='memory_embeddings'"
        )
    }
    assert {"idx_memory_embeddings_memory_id", "idx_memory_embeddings_model"} <= indexes

    connection.execute(
        "INSERT INTO memories (id, project, content) VALUES ('m2', 'p', 'x')"
    )
    connection.execute(
        "INSERT INTO memory_embeddings (memory_id, model_name, dimensions, vector_blob) "
        "VALUES ('m2', 'model', 1, ?)",
        (struct.pack("<1f", 1.0),),
    )
    default = connection.execute(
        "SELECT quantization FROM memory_embeddings WHERE memory_id='m2'"
    ).fetchone()[0]
    assert default == "float32"


def test_memory_store_defaults_new_embeddings_to_float32() -> None:
    store = SqliteStore(":memory:")
    memories = MemoryStore(store)
    memory = memories.create_memory(
        "content", project="p", embedding=[0.6, 0.8]
    )
    embedding = memories.get_embedding(memory["id"])

    assert DEFAULT_EMBEDDING_QUANTIZATION == "float32"
    assert embedding["quantization"] == "float32"
    assert store.schema_version() == max(m.version for m in BUILTIN_MIGRATIONS)
