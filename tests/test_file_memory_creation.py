"""Tests for LLM-authored file memory creation.

Covers the three layers of the feature:

* :mod:`repository_ingestion.file_memory_prompt` — prompt rendering and the
  forgiving JSON response parser.
* :mod:`repository_ingestion.file_memory_agent` — the LLM agent that parses a
  file's contents into a memory chunk carrying path, dependencies, exports and
  summary, plus its persistence into the memory store.
* The package-level convenience wrapper and exports.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from repository_ingestion import (
    FileMemoryAgent,
    FileMemoryBatchResult,
    FileMemoryChunk,
    FileMemoryResult,
    build_file_memory_prompt,
    create_file_memory_chunks,
    parse_file_memory_response,
    render_chunk_content,
)
from repository_ingestion.file_memory_agent import FileMemoryAgent as _AgentAlias


# ---------------------------------------------------------------------------
# A deterministic, dependency-free embedder so tests never download models.
# ---------------------------------------------------------------------------
class _FakeEmbedder:
    model_name = "fake-embedder"
    quantization = "none"
    dimensions = 8

    def _vec(self, text: str):
        # Cheap deterministic bag-of-words hash into 8 dims.
        vec = [0.0] * self.dimensions
        for token in str(text).lower().split():
            vec[hash(token) % self.dimensions] += 1.0
        norm = sum(x * x for x in vec) ** 0.5 or 1.0
        return [x / norm for x in vec]

    def embed_query(self, text: str):
        return self._vec(text)

    def embed_passage(self, text: str):
        return self._vec(text)

    def embed_passages(self, texts):
        return [self._vec(t) for t in texts]


def _make_memory(tmp_path: Path):
    from memory import MemorySubsystem

    return MemorySubsystem(db_path=tmp_path / "file_memory.db", embedder=_FakeEmbedder())


def _llm_reply(summary: str, dependencies, exports, tags=None) -> str:
    return json.dumps(
        {
            "summary": summary,
            "dependencies": list(dependencies),
            "exports": list(exports),
            "tags": list(tags or []),
        }
    )


# ---------------------------------------------------------------------------
# Prompt rendering
# ---------------------------------------------------------------------------
def test_build_file_memory_prompt_includes_path_language_and_contents():
    prompt = build_file_memory_prompt(
        "pkg/module.py",
        "import os\n\ndef run():\n    return os.getcwd()\n",
        language="python",
        dependencies=["os"],
        exports=["run"],
    )
    assert "pkg/module.py" in prompt
    assert "python" in prompt
    assert "import os" in prompt
    assert "DETECTED DEPENDENCIES: os" in prompt
    assert "DETECTED EXPORTS: run" in prompt
    # The prompt must ask for the structured JSON contract.
    assert '"summary"' in prompt
    assert '"dependencies"' in prompt
    assert '"exports"' in prompt


def test_build_file_memory_prompt_truncates_large_contents():
    big = "x" * 5000
    prompt = build_file_memory_prompt("big.txt", big, max_content_chars=100)
    assert "truncated" in prompt.lower()
    # The full 5000-char body must not be embedded.
    assert big not in prompt


# ---------------------------------------------------------------------------
# Response parsing
# ---------------------------------------------------------------------------
def test_parse_file_memory_response_handles_fenced_json():
    raw = "```json\n" + _llm_reply("Parses config", ["yaml"], ["load"]) + "\n```"
    chunk = parse_file_memory_response(raw, path="cfg.py", language="python")
    assert chunk is not None
    assert chunk.path == "cfg.py"
    assert chunk.summary == "Parses config"
    assert chunk.dependencies == ["yaml"]
    assert chunk.exports == ["load"]
    assert chunk.source == "llm"
    # Content is rendered and self-describing.
    assert "cfg.py" in chunk.content
    assert "yaml" in chunk.content
    assert "load" in chunk.content


def test_parse_file_memory_response_handles_json_embedded_in_prose():
    raw = "Sure! Here is the description:\n" + _llm_reply("Does a thing", ["a"], ["b"]) + "\nHope that helps."
    chunk = parse_file_memory_response(raw, path="x.py")
    assert chunk is not None
    assert chunk.summary == "Does a thing"


def test_parse_file_memory_response_falls_back_to_hints_when_fields_missing():
    raw = json.dumps({"summary": "Only a summary"})
    chunk = parse_file_memory_response(
        raw,
        path="x.py",
        language="python",
        fallback_dependencies=["os", "sys"],
        fallback_exports=["main"],
        fallback_summary="fallback summary",
    )
    assert chunk is not None
    assert chunk.summary == "Only a summary"
    assert chunk.dependencies == ["os", "sys"]
    assert chunk.exports == ["main"]


def test_parse_file_memory_response_returns_none_for_unparseable_text():
    assert parse_file_memory_response("not json at all", path="x.py") is None
    assert parse_file_memory_response("", path="x.py") is None


def test_render_chunk_content_always_includes_required_fields():
    chunk = FileMemoryChunk(
        path="a/b.py",
        summary="A summary",
        dependencies=["dep1", "dep2"],
        exports=["exp1"],
        language="python",
    )
    content = render_chunk_content(chunk)
    assert "File: a/b.py" in content
    assert "Summary: A summary" in content
    assert "dep1" in content and "dep2" in content
    assert "exp1" in content


# ---------------------------------------------------------------------------
# Agent: LLM parsing per file
# ---------------------------------------------------------------------------
def test_agent_create_chunk_uses_llm_reply():
    captured: list[str] = []

    def fake_model(prompt: str) -> str:
        captured.append(prompt)
        return _llm_reply("Adds two numbers", ["math"], ["add"], tags=["util"])

    agent = FileMemoryAgent(model=fake_model, persist_memories=False)
    chunk = agent.create_chunk(
        "calc.py",
        "import math\n\ndef add(a, b):\n    return a + b\n",
        language="python",
        dependencies=["math"],
        exports=["add"],
    )
    assert captured, "the LLM must be invoked with a prompt"
    assert "calc.py" in captured[0]
    assert chunk.path == "calc.py"
    assert chunk.summary == "Adds two numbers"
    assert chunk.dependencies == ["math"]
    assert chunk.exports == ["add"]
    assert chunk.source == "llm"


def test_agent_falls_back_when_no_model_configured():
    agent = FileMemoryAgent(model=None, persist_memories=False)
    chunk = agent.create_chunk(
        "calc.py",
        "def add(a, b):\n    return a + b\n",
        language="python",
        dependencies=["math"],
        exports=["add"],
        fallback_summary="Adds two numbers",
    )
    assert chunk.source == "fallback"
    assert chunk.path == "calc.py"
    assert chunk.summary == "Adds two numbers"
    assert chunk.dependencies == ["math"]
    assert chunk.exports == ["add"]


def test_agent_falls_back_when_model_raises():
    def broken_model(prompt: str) -> str:
        raise RuntimeError("boom")

    agent = FileMemoryAgent(model=broken_model, persist_memories=False)
    chunk = agent.create_chunk(
        "calc.py",
        "def add(a, b):\n    return a + b\n",
        language="python",
        dependencies=["math"],
        exports=["add"],
        fallback_summary="Adds two numbers",
    )
    assert chunk.source == "fallback"
    assert chunk.summary == "Adds two numbers"


def test_agent_falls_back_when_model_returns_garbage():
    agent = FileMemoryAgent(model=lambda p: "I cannot help with that.", persist_memories=False)
    chunk = agent.create_chunk(
        "calc.py",
        "def add(a, b):\n    return a + b\n",
        language="python",
        dependencies=["math"],
        exports=["add"],
        fallback_summary="Adds two numbers",
    )
    assert chunk.source == "fallback"


# ---------------------------------------------------------------------------
# Agent: reading files from disk
# ---------------------------------------------------------------------------
def test_agent_create_chunk_for_file_reads_and_parses(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "calc.py").write_text(
        "import math\n\ndef add(a, b):\n    return a + b\n", encoding="utf-8"
    )

    def fake_model(prompt: str) -> str:
        return _llm_reply("Adds two numbers", ["math"], ["add"])

    agent = FileMemoryAgent(model=fake_model, persist_memories=False)
    result = agent.create_chunk_for_file(repo, "calc.py")
    assert result is not None
    assert result.chunk.path == "calc.py"
    assert result.chunk.summary == "Adds two numbers"
    assert result.chunk.dependencies == ["math"]
    assert result.chunk.exports == ["add"]
    assert result.persisted is False
    assert result.memory_id is None


def test_agent_create_chunk_for_file_skips_binary(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "blob.bin").write_bytes(b"\x00\x01\x02\x03binary")
    agent = FileMemoryAgent(model=lambda p: "{}", persist_memories=False)
    assert agent.create_chunk_for_file(repo, "blob.bin") is None


def test_agent_create_chunk_for_file_rejects_path_escape(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    agent = FileMemoryAgent(model=lambda p: "{}", persist_memories=False)
    with pytest.raises(ValueError):
        agent.create_chunk_for_file(repo, "../outside.py")


def test_agent_create_chunk_for_file_returns_none_for_missing(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    agent = FileMemoryAgent(model=lambda p: "{}", persist_memories=False)
    assert agent.create_chunk_for_file(repo, "does_not_exist.py") is None


# ---------------------------------------------------------------------------
# Agent: batch + repository walk
# ---------------------------------------------------------------------------
def test_agent_create_chunks_for_repository(tmp_path: Path):
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "a.py").write_text("import os\n\ndef a():\n    pass\n", encoding="utf-8")
    (repo / "pkg" / "b.py").write_text("import sys\n\ndef b():\n    pass\n", encoding="utf-8")

    def fake_model(prompt: str) -> str:
        if "pkg/a.py" in prompt:
            return _llm_reply("Module A", ["os"], ["a"])
        return _llm_reply("Module B", ["sys"], ["b"])

    agent = FileMemoryAgent(model=fake_model, persist_memories=False)
    batch = agent.create_chunks_for_repository(repo)
    assert isinstance(batch, FileMemoryBatchResult)
    paths = {chunk.path for chunk in batch.chunks}
    assert paths == {"pkg/a.py", "pkg/b.py"}
    by_path = {chunk.path: chunk for chunk in batch.chunks}
    assert by_path["pkg/a.py"].summary == "Module A"
    assert by_path["pkg/a.py"].dependencies == ["os"]
    assert by_path["pkg/a.py"].exports == ["a"]
    assert by_path["pkg/b.py"].summary == "Module B"


# ---------------------------------------------------------------------------
# Persistence into the memory store
# ---------------------------------------------------------------------------
def test_agent_persists_chunk_into_memory_store(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "calc.py").write_text(
        "import math\n\ndef add(a, b):\n    return a + b\n", encoding="utf-8"
    )

    memory = _make_memory(tmp_path)

    def fake_model(prompt: str) -> str:
        return _llm_reply("Adds two numbers", ["math"], ["add"], tags=["util"])

    agent = FileMemoryAgent(
        memory_subsystem=memory,
        model=fake_model,
        project="agentic",
        persist_memories=True,
    )
    result = agent.create_chunk_for_file(repo, "calc.py")
    assert result is not None
    assert result.persisted is True
    assert result.memory_id

    stored = memory.store.get_memory(result.memory_id)
    assert stored is not None
    assert stored["category"] == "file"
    assert stored["project"] == "agentic"
    # The persisted memory content carries path, dependencies, exports, summary.
    assert "calc.py" in stored["content"]
    assert "math" in stored["content"]
    assert "add" in stored["content"]
    assert "Adds two numbers" in stored["content"]
    # Metadata mirrors the structured chunk fields.
    assert stored["metadata"]["path"] == "calc.py"
    assert stored["metadata"]["dependencies"] == ["math"]
    assert stored["metadata"]["exports"] == ["add"]


def test_agent_does_not_persist_when_disabled(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    memory = _make_memory(tmp_path)
    agent = FileMemoryAgent(
        memory_subsystem=memory,
        model=lambda p: _llm_reply("Adds", [], ["add"]),
        persist_memories=False,
    )
    result = agent.create_chunk_for_file(repo, "calc.py")
    assert result is not None
    assert result.persisted is False
    assert result.memory_id is None
    assert memory.count_active_memories(project="default") == 0


def test_agent_persist_chunk_without_memory_subsystem_returns_none():
    agent = FileMemoryAgent(memory_subsystem=None, model=lambda p: "{}", persist_memories=True)
    chunk = FileMemoryChunk(path="x.py", summary="s", dependencies=[], exports=[])
    assert agent.persist_chunk(chunk) is None


# ---------------------------------------------------------------------------
# Convenience wrapper + exports
# ---------------------------------------------------------------------------
def test_create_file_memory_chunks_wrapper(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "one.py").write_text("import os\n\ndef one():\n    pass\n", encoding="utf-8")

    batch = create_file_memory_chunks(
        repo,
        model=lambda p: _llm_reply("One module", ["os"], ["one"]),
        persist_memories=False,
    )
    assert len(batch.chunks) == 1
    assert batch.chunks[0].path == "one.py"
    assert batch.chunks[0].summary == "One module"


def test_public_exports_are_importable():
    assert _AgentAlias is FileMemoryAgent
    assert FileMemoryResult(chunk=FileMemoryChunk(path="x")).to_dict()["persisted"] is False
    assert FileMemoryChunk(path="x").to_dict()["path"] == "x"
