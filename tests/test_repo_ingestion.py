"""Tests for repository ingestion dry-run, limits, and CLI flags."""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from pipelines.repo_ingestion import (  # noqa: E402
    main,
    resolve_repo_root,
    run_pipeline,
)
from repository_ingestion.file_memory_prompt import (  # noqa: E402
    build_file_memory_prompt,
)
from repository_ingestion.file_memory_agent import FileMemoryAgent  # noqa: E402
from storage.projects import ProjectRepository  # noqa: E402
from storage.sqlite import SqliteStore  # noqa: E402


class FakeModel:
    """Fake chat model returning valid file/folder memory JSON.

    Records the system role prompt and user payload separately so tests can
    assert that the ``file_summary`` role is sent first.
    """

    def __init__(self) -> None:
        self.file_prompts: list[str] = []
        self.folder_prompts: list[str] = []
        self.file_system_prompts: list[str] = []
        self.file_user_prompts: list[str] = []

    def invoke(self, messages) -> str:
        if isinstance(messages, str):
            return self._reply(messages)
        system_prompt = ""
        user_prompt = ""
        for message in messages:
            content = str(getattr(message, "content", message))
            if type(message).__name__ == "SystemMessage":
                system_prompt = content
            elif type(message).__name__ == "HumanMessage":
                user_prompt = content
        if _is_file_payload(user_prompt):
            self.file_system_prompts.append(system_prompt)
            self.file_user_prompts.append(user_prompt)
            self.file_prompts.append(user_prompt)
        else:
            self.folder_prompts.append(user_prompt)
        return self._reply(user_prompt)

    def __call__(self, prompt: str) -> str:
        return self.invoke(prompt)

    def _reply(self, user_prompt: str) -> str:
        if _is_file_payload(user_prompt):
            path = file_header_path(user_prompt) or "file"
            payload = {
                "name": Path(path).name,
                "description": f"desc {path}",
                "dependencies": [],
                "exports": [
                    {
                        "name": "main",
                        "signature": [{"name": "argv", "type": "list[str]"}],
                        "returns": "int",
                    }
                ],
                "tags": ["test"],
            }
        else:
            payload = {
                "name": "folder",
                "description": "folder desc",
                "tags": ["test"],
            }
        return json.dumps(payload)


def _is_file_payload(prompt: str) -> bool:
    """Return True for rendered single-file payloads (text or binary header)."""
    if "path: : size" in prompt:
        return True
    stripped = prompt.strip()
    return (
        "::" in stripped
        and "\n" not in stripped
        and "CHILD" not in prompt
    )


def file_header_path(prompt: str) -> str:
    """Extract the relative path from a rendered file payload header."""
    lines = [line for line in prompt.splitlines() if "::" in line]
    if not lines:
        return ""
    return lines[0].split(" :: ", 1)[0].split("::", 1)[0].strip()


class RecordingMemoryStore:
    """Fake store that records any persistence attempt."""

    def __init__(self, store: SqliteStore) -> None:
        self.store = store
        self.created: list[dict] = []
        self.deleted: list[dict] = []

    def create_memory(self, *args, **kwargs):
        self.created.append({"args": args, "kwargs": kwargs})
        return {"id": "mem-1"}

    def delete_by_type(self, **kwargs):
        self.deleted.append(kwargs)
        return 0


def _make_repo(root: Path) -> None:
    (root / "a.py").write_text("print('a')\n", encoding="utf-8")
    pkg = root / "pkg"
    pkg.mkdir()
    (pkg / "b.py").write_text("print('b')\n", encoding="utf-8")
    deep = pkg / "deep"
    deep.mkdir()
    (deep / "c.py").write_text("print('c')\n", encoding="utf-8")


def _registered_store(tmp_path: Path, name: str = "proj-1") -> SqliteStore:
    store = SqliteStore(":memory:")
    ProjectRepository(store).register_project(name, tmp_path)
    return store


def _parse_lines(text: str) -> list[dict]:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def test_resolve_repo_root_reads_path_from_projects_table(tmp_path):
    store = _registered_store(tmp_path, "my-project")
    assert resolve_repo_root("my-project", store=store) == tmp_path.resolve()
    # Matching is case-insensitive on name.
    assert resolve_repo_root("My-Project", store=store) == tmp_path.resolve()


def test_resolve_repo_root_errors_when_project_missing():
    store = SqliteStore(":memory:")
    with pytest.raises(FileNotFoundError) as excinfo:
        resolve_repo_root("nope", store=store)
    assert "No project matches" in str(excinfo.value)


def test_resolve_repo_root_errors_when_project_is_ambiguous(tmp_path):
    store = SqliteStore(":memory:")
    repository = ProjectRepository(store)
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    repository.register_project("shared", tmp_path / "a")
    # Insert a second project whose name differs only by case. The unique id
    # constraint permits this because the id is a distinct slug.
    with store.transaction() as connection:
        connection.execute(
            """
            INSERT INTO projects (id, name, path)
            VALUES ('shared-second', 'SHARED', ?);
            """,
            (str((tmp_path / "b").resolve()),),
        )
    with pytest.raises(ValueError) as excinfo:
        resolve_repo_root("shared", store=store)
    assert "ambiguous" in str(excinfo.value)


def test_dry_run_dumps_ordered_plan_and_streams_memories(tmp_path):
    _make_repo(tmp_path)
    model = FakeModel()
    store = _registered_store(tmp_path)
    memory_store = RecordingMemoryStore(store)
    stream = io.StringIO()

    output = run_pipeline(
        "ingest the repository",
        "proj-1",
        model=model,
        memory_store=memory_store,
        store=store,
        dry_run=True,
        stream=stream,
    )

    assert output["ok"] is True
    assert output["results"]["dry_run"] is True
    assert memory_store.created == []
    assert memory_store.deleted == []

    records = _parse_lines(stream.getvalue())
    plan = records[0]
    assert plan["type"] == "ingestion_plan"
    # Deepest nested paths first, then deterministic path order.
    assert plan["files"] == ["pkg/deep/c.py", "pkg/b.py", "a.py"]
    assert plan["folders"] == ["pkg/deep", "pkg", ""]

    types = [record["type"] for record in records]
    assert types == [
        "ingestion_plan",
        "file_memory",
        "file_memory",
        "file_memory",
        "folder_memory",
        "folder_memory",
        "folder_memory",
    ]
    streamed_paths = [
        record["memory"]["path"]
        for record in records
        if record["type"] == "file_memory"
    ]
    assert streamed_paths == ["pkg/deep/c.py", "pkg/b.py", "a.py"]
    assert output["count"] == 6


def test_limit_files_caps_llm_file_calls(tmp_path):
    _make_repo(tmp_path)
    model = FakeModel()
    store = _registered_store(tmp_path)

    output = run_pipeline(
        "ingest the repository",
        "proj-1",
        model=model,
        store=store,
        persist_memories=False,
        limit_files=2,
        limit_folders=0,
    )

    assert output["ok"] is True
    assert len(model.file_prompts) == 2
    assert model.folder_prompts == []
    assert output["results"]["file_memories"] == 2
    assert output["results"]["limit_files"] == 2
    # Files were limited after deepest-first ordering.
    assert "pkg/deep/c.py" in model.file_prompts[0]


def test_limit_folders_caps_llm_folder_calls(tmp_path):
    _make_repo(tmp_path)
    model = FakeModel()
    store = _registered_store(tmp_path)

    output = run_pipeline(
        "ingest the repository",
        "proj-1",
        model=model,
        store=store,
        persist_memories=False,
        limit_files=0,
        limit_folders=1,
    )

    assert output["ok"] is True
    assert model.file_prompts == []
    assert len(model.folder_prompts) == 1
    assert output["results"]["folder_memories"] == 1
    assert output["results"]["limit_folders"] == 1


def test_negative_limits_are_rejected(tmp_path):
    store = _registered_store(tmp_path)
    with pytest.raises(ValueError):
        run_pipeline("prompt", "proj-1", store=store, limit_files=-1)
    with pytest.raises(ValueError):
        run_pipeline("prompt", "proj-1", store=store, limit_folders=-1)


def test_cli_dry_run_and_limits_emit_ndjson_without_persisting(
    tmp_path, telemetry
):
    _make_repo(tmp_path)
    model = FakeModel()
    store = _registered_store(tmp_path, "agentic")
    memory_store = RecordingMemoryStore(store)
    stdout = io.StringIO()

    rc = main(
        [
            "--project",
            "agentic",
            "--dry-run",
            "--limit-files",
            "1",
            "--limit-folders",
            "1",
        ],
        stdin=io.StringIO(""),
        stdout=stdout,
        model=model,
        memory_store=memory_store,
        store=store,
        telemetry=telemetry,
    )

    assert rc == 0
    assert memory_store.created == []
    assert memory_store.deleted == []

    records = _parse_lines(stdout.getvalue())
    plan = records[0]
    assert plan["type"] == "ingestion_plan"
    assert plan["files"] == ["pkg/deep/c.py"]
    assert plan["folders"] == ["pkg/deep"]

    final = records[-1]
    assert final["ok"] is True
    assert final["results"]["dry_run"] is True
    assert final["results"]["file_memories"] == 1
    assert final["results"]["folder_memories"] == 1
    # NDJSON: every line is a standalone JSON object, no pretty-printing.
    for line in stdout.getvalue().splitlines():
        if line.strip():
            assert "\n" not in line
            json.loads(line)


def test_file_summary_role_is_sent_first_with_rendered_payload(tmp_path):
    _make_repo(tmp_path)
    model = FakeModel()
    store = _registered_store(tmp_path)

    run_pipeline(
        "ingest the repository",
        "proj-1",
        model=model,
        store=store,
        persist_memories=False,
        limit_files=1,
        limit_folders=0,
    )

    assert len(model.file_system_prompts) == 1
    system_prompt = model.file_system_prompts[0]
    assert "file summary" in system_prompt
    user_prompt = model.file_user_prompts[0]
    assert user_prompt.startswith("path: : size\n")
    assert "pkg/deep/c.py :: " in user_prompt
    assert "\ncontents:\nprint('c')\n" in user_prompt


def test_build_file_memory_prompt_small_text_file():
    prompt = build_file_memory_prompt(
        "src/example.py", "print('hi')\n", size_bytes=11
    )
    assert prompt == (
        "path: : size\n"
        "src/example.py :: 11\n"
        "\n"
        "contents:\n"
        "print('hi')\n"
    )


def test_build_file_memory_prompt_binary_file_is_metadata_only():
    prompt = build_file_memory_prompt(
        "assets/logo.png", "", size_bytes=4096, is_binary=True
    )
    assert prompt == "assets/logo.png::4096"


def test_build_file_memory_prompt_data_store_previews_first_50_lines():
    lines = [f"row-{index}" for index in range(60)]
    content = "\n".join(lines) + "\n"
    prompt = build_file_memory_prompt("data/records.csv", content, size_bytes=999)
    header = prompt.splitlines()[1]
    assert header.startswith("data/records.csv (first 50 of 60 lines; 10 lines elided)")
    assert ":: 999" in header
    assert "row-0" in prompt
    assert "row-49" in prompt
    assert "row-50" not in prompt
    assert "10 lines elided" in prompt.splitlines()[-1]


def test_summarizer_reply_is_stored_verbatim():
    raw = "not json at all — the summarizer can return prose and we keep it."

    def model(_prompt: str) -> str:
        return raw

    agent = FileMemoryAgent(model=model, persist_memories=False)
    chunk = agent.create_file_chunk("src/example.py", "print('hi')\n")
    # Content is the untouched reply; only SQLite-mapped fields are derived.
    assert chunk.content == raw
    assert chunk.source == "llm"
    assert chunk.description


def test_persistence_passes_embedding_to_store():
    def model(_prompt: str) -> str:
        return "verbatim summarizer reply"

    captured: dict = {}

    class Store:
        store = None

        def create_memory(self, content, **kwargs):
            captured["content"] = content
            captured["kwargs"] = kwargs
            return {"id": "mem-1"}

    agent = FileMemoryAgent(
        model=model,
        memory_store=Store(),
        persist_memories=True,
        embedder=lambda text: [0.1, 0.2, 0.3],
    )
    memory_id = agent.persist_file_chunk(
        agent.create_file_chunk("src/example.py", "print('hi')\n")
    )
    assert memory_id == "mem-1"
    assert captured["content"] == "verbatim summarizer reply"
    assert captured["kwargs"]["embedding"] == [0.1, 0.2, 0.3]


def test_persistence_succeeds_without_embedding_when_embedder_fails():
    from storage.memory_store import MemoryStore  # noqa: E402

    store = MemoryStore(SqliteStore(":memory:"))

    def failing_embedder(_text: str):
        raise RuntimeError("encoder down")

    agent = FileMemoryAgent(
        model=lambda _p: "reply",
        memory_store=store,
        persist_memories=True,
        embedder=failing_embedder,
    )
    chunk = agent.create_file_chunk("src/example.py", "print('hi')\n")
    memory_id = agent.persist_file_chunk(chunk)
    assert memory_id is not None
    assert store.get_embedding(memory_id) is None


def test_blank_summarizer_reply_falls_back_to_deterministic_content():
    def model(_prompt: str) -> str:
        return "   "

    agent = FileMemoryAgent(model=model, persist_memories=False)
    chunk = agent.create_file_chunk("src/example.py", "print('hi')\n")
    assert chunk.source == "fallback"
    assert "src/example.py" in chunk.content
    assert "Exports:" not in chunk.content


def test_build_file_memory_prompt_large_code_file_elides_indented_blocks():
    lines = ["def outer():"]
    lines.extend(f"    step_{index} = {index}" for index in range(520))
    lines.append("def tail():")
    lines.append("    return 1")
    content = "\n".join(lines) + "\n"
    prompt = build_file_memory_prompt(
        "src/big.py", content, size_bytes=len(content)
    )
    header = prompt.splitlines()[1]
    assert header.startswith("src/big.py (indented blocks elided; 523 lines total)")
    body = prompt.split("contents:", 1)[1]
    assert "def outer():" in body
    assert "def tail():" in body
    assert " <...>" in body
    assert "step_0" not in body
    assert "return 1" not in body


def test_cli_bails_when_project_not_registered(tmp_path, telemetry):
    store = SqliteStore(":memory:")
    stdout = io.StringIO()
    rc = main(
        ["--project", "missing", "--dry-run"],
        stdin=io.StringIO(""),
        stdout=stdout,
        model=FakeModel(),
        store=store,
        telemetry=telemetry,
    )
    assert rc == 1
    payload = json.loads(stdout.getvalue())
    assert payload["ok"] is False
    assert "No project matches" in payload["error"]


def test_cli_bails_when_project_is_ambiguous(tmp_path, telemetry):
    store = SqliteStore(":memory:")
    repository = ProjectRepository(store)
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    repository.register_project("shared", tmp_path / "a")
    with store.transaction() as connection:
        connection.execute(
            """
            INSERT INTO projects (id, name, path)
            VALUES ('shared-second', 'SHARED', ?);
            """,
            (str((tmp_path / "b").resolve()),),
        )
    stdout = io.StringIO()
    rc = main(
        ["--project", "shared", "--dry-run"],
        stdin=io.StringIO(""),
        stdout=stdout,
        model=FakeModel(),
        store=store,
        telemetry=telemetry,
    )
    assert rc == 1
    payload = json.loads(stdout.getvalue())
    assert payload["ok"] is False
    assert "ambiguous" in payload["error"]
