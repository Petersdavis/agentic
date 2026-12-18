"""Tests for the standalone task grooming LangGraph pipeline."""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from langchain_core.language_models.chat_models import BaseChatModel  # noqa: E402
from langchain_core.messages import AIMessage, SystemMessage  # noqa: E402
from langchain_core.outputs import ChatGeneration, ChatResult  # noqa: E402

from pipelines.base import parse_json_response  # noqa: E402
from pipelines.task_groomer import (  # noqa: E402
    main,
    merge_task,
    normalize_chunks,
    run_pipeline,
)


BRIEF = {
    "title": "CSV export",
    "problem_statement": "Export tasks to CSV",
    "goals": ["Provide CSV export"],
    "user_stories": [],
    "functional_requirements": ["Export writes CSV"],
    "design_decisions": ["Choose a CSV dependency"],
    "assumptions": [],
    "open_questions": [],
    "acceptance_criteria": ["CSV file is written"],
}

CHUNK_ONE = {
    "id": "task-001",
    "title": "Choose CSV dependency",
    "summary": "Pick the CSV dependency.",
    "order": 1,
    "depends_on": [],
    "ownership": "worker",
    "start_boundary": "no csv dependency chosen",
    "stop_boundary": "dependency recorded",
    "scope": ["choose package"],
    "out_of_scope": ["write exporter"],
    "api_intent": ["dependency choice"],
    "outputs": [
        {
            "artifact": "CSV dependency decision",
            "location": "docs/decisions/0001-csv.md",
        }
    ],
    "inputs": [],
}

CHUNK_TWO = {
    "id": "task-002",
    "title": "Implement CSV exporter",
    "summary": "Write exporter using task-001 dependency.",
    "order": 2,
    "depends_on": ["task-001"],
    "ownership": "worker",
    "start_boundary": "after task-001",
    "stop_boundary": "exporter tests pass",
    "scope": ["write exporter"],
    "out_of_scope": ["CLI"],
    "api_intent": ["export_tasks_to_csv"],
    "outputs": [
        {"artifact": "CSV exporter", "location": "src/export/csv_exporter.py"}
    ],
    "inputs": [
        {
            "from_task": "task-001",
            "artifact": "CSV dependency decision",
            "location": "docs/decisions/0001-csv.md",
        }
    ],
}


class ScriptedModel(BaseChatModel):
    """Fake model returning scripted JSON payloads.

    ``responses`` are consumed in order for the sequential stages. Groom
    responses are additionally ``routed_responses`` keyed by chunk id, because
    the LangGraph ``Send`` fan-out runs groom nodes concurrently and arrival
    order is nondeterministic.
    """

    responses: list
    routed_responses: dict = {}
    calls: list = []

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.calls.append(list(messages))
        prompt_text = " ".join(
            str(getattr(message, "content", message)) for message in messages
        )
        current_chunk = self._current_chunk_section(prompt_text)
        if current_chunk is not None:
            for chunk_id, message in self.routed_responses.items():
                if f'"id": "{chunk_id}"' in current_chunk:
                    return ChatResult(
                        generations=[ChatGeneration(message=message)]
                    )
        if not self.responses:
            raise AssertionError("model invoked more times than expected")
        return ChatResult(generations=[ChatGeneration(message=self.responses.pop(0))])

    @staticmethod
    def _current_chunk_section(prompt_text: str) -> str | None:
        start = prompt_text.find("Current chunk:")
        if start == -1:
            return None
        section = prompt_text[start:]
        end = section.find("Other chunks")
        return section[:end] if end != -1 else section


class MemoryManagerStub(BaseChatModel):
    """Fake memory_manager model returning a fixed memory list."""

    memories: list = []
    prompts: list = []

    @property
    def _llm_type(self) -> str:
        return "memory-manager-stub"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.prompts.append(list(messages))
        return ChatResult(
            generations=[
                ChatGeneration(message=AIMessage(content=json.dumps(self.memories)))
            ]
        )


def _fenced(payload) -> AIMessage:
    return AIMessage(content=f"```json\n{json.dumps(payload)}\n```")


def _scripted_model(two_chunks: bool = True) -> ScriptedModel:
    chunks = [CHUNK_ONE, CHUNK_TWO] if two_chunks else [CHUNK_ONE]
    responses = [_fenced(BRIEF), _fenced(chunks)]
    routed: dict = {}
    for chunk in chunks:
        # Groom output intentionally omits inputs to verify chunk links survive.
        routed[chunk["id"]] = _fenced(
            {
                "id": chunk["id"],
                "title": f"Groomed: {chunk['title']}",
                "summary": chunk["summary"],
                "requirements": [f"req for {chunk['id']}"],
                "acceptance_criteria": [f"accept for {chunk['id']}"],
                "api": [],
                "files_to_create": [
                    {"path": f"src/{chunk['id']}.py", "purpose": "impl"}
                ],
                "files_to_modify": [],
                "tests": [
                    {"path": f"tests/test_{chunk['id']}.py", "description": "t"}
                ],
                "notes": "",
            }
        )
    return ScriptedModel(responses=responses, routed_responses=routed)


def test_parse_json_response_handles_fences_and_prose():
    text = "Here you go:\n```json\n{\"a\": 1}\n```\nDone."
    assert parse_json_response(text, dict) == {"a": 1}
    prose = "Sure: [{\"id\": \"task-001\"}] thanks"
    assert parse_json_response(prose, list) == [{"id": "task-001"}]


def test_run_pipeline_produces_ordered_linked_tasks():
    model = _scripted_model()
    output = run_pipeline(
        "Add CSV export",
        "proj-1",
        model=model,
        memory_manager_model=MemoryManagerStub(),
    )
    assert output["ok"] is True
    tasks = output["results"]
    assert [t["id"] for t in tasks] == ["task-001", "task-002"]
    assert [t["order"] for t in tasks] == [1, 2]

    first, second = tasks
    assert first["status"] == "pending"
    assert first["ownership"] == "worker"
    assert first["outputs"][0]["location"] == "docs/decisions/0001-csv.md"

    # Linkage from chunk survived even though groom output omitted inputs.
    assert second["depends_on"] == ["task-001"]
    assert second["inputs"] == [
        {
            "from_task": "task-001",
            "artifact": "CSV dependency decision",
            "location": "docs/decisions/0001-csv.md",
        }
    ]
    assert second["files_to_create"] == [
        {"path": "src/task-002.py", "purpose": "impl"}
    ]
    # Groom returned no api objects, so api is derived from chunk api_intent.
    assert second["api"] == [{"description": "export_tasks_to_csv"}]
    assert second["api_intent"] == ["export_tasks_to_csv"]


def test_run_pipeline_reports_malformed_chunker_output():
    model = ScriptedModel(
        responses=[
            _fenced(BRIEF),
            AIMessage(content="not json at all"),
            AIMessage(content="still not json"),
            AIMessage(content="nope"),
        ]
    )
    output = run_pipeline(
        "Add CSV export",
        "proj-1",
        model=model,
        memory_manager_model=MemoryManagerStub(),
    )
    assert output["ok"] is False
    assert "chunk failed" in output["error"]
    assert "3 attempts" in output["error"]
    assert output["results"] == []


def test_run_pipeline_retries_chunker_until_valid_json():
    model = _scripted_model(two_chunks=False)
    model.responses.insert(1, AIMessage(content="not json at all"))
    output = run_pipeline(
        "Add CSV export",
        "proj-1",
        model=model,
        memory_manager_model=MemoryManagerStub(),
    )
    assert output["ok"] is True
    assert [t["id"] for t in output["results"]] == ["task-001"]
    assert len(model.responses) == 0


def test_run_pipeline_rejects_dependency_on_later_chunk():
    bad_chunk = dict(CHUNK_TWO, id="task-001", order=1, depends_on=["task-002"])
    other = dict(CHUNK_ONE, id="task-002", order=2, inputs=[], outputs=[])
    model = ScriptedModel(
        responses=[_fenced(BRIEF), _fenced([bad_chunk, other])]
    )
    output = run_pipeline(
        "Add CSV export",
        "proj-1",
        model=model,
        memory_manager_model=MemoryManagerStub(),
    )
    assert output["ok"] is False
    assert "chunk failed" in output["error"]
    assert "earlier" in output["error"]
    # No retries: valid JSON whose ordering is wrong fails deterministically.
    assert len(model.responses) == 0


def test_normalize_chunks_assigns_ids_and_orders():
    chunks = normalize_chunks([{"title": "a"}, {"title": "b"}])
    assert [c["id"] for c in chunks] == ["task-001", "task-002"]
    assert [c["order"] for c in chunks] == [1, 2]
    assert all(c["depends_on"] == [] for c in chunks)


def test_normalize_chunks_avoids_id_collision_and_honors_order():
    chunks = normalize_chunks(
        [{"title": "a"}, {"id": "task-001", "order": 1}, {"id": "task-002"}]
    )
    ids = [c["id"] for c in chunks]
    assert len(ids) == len(set(ids))
    # Generated id did not collide with the explicitly supplied task-001.
    assert set(ids) == {"task-001", "task-002", "task-003"}
    # Missing order defaults to input position (1-based); ties break by id.
    assert [(c["id"], c["order"]) for c in chunks] == [
        ("task-001", 1),
        ("task-003", 1),
        ("task-002", 3),
    ]


def test_merge_task_adds_api_from_api_intent_when_groom_empty():
    merged = merge_task(CHUNK_TWO, {"files_to_create": []})
    assert merged["api"] == [{"description": "export_tasks_to_csv"}]
    assert merged["inputs"] == CHUNK_TWO["inputs"]


def test_groom_stage_queries_memory_manager_and_injects_memories():
    memories = [
        {
            "type": "file",
            "name": "src/export/csv_exporter.py",
            "path": "src/export/csv_exporter.py",
            "summary": "CSV exporter helper module",
        }
    ]
    memory_manager = MemoryManagerStub(memories=memories)
    model = _scripted_model(two_chunks=False)
    output = run_pipeline(
        "Add CSV export",
        "proj-1",
        model=model,
        memory_manager_model=memory_manager,
    )
    assert output["ok"] is True
    # memory_manager was asked about the specific chunk before grooming.
    assert len(memory_manager.prompts) == 1
    manager_text = " ".join(
        str(getattr(message, "content", message))
        for message in memory_manager.prompts[0]
    )
    assert "Choose CSV dependency" in manager_text
    # The groomer received the memories as a message directly after the
    # system prompt, ahead of the user payload.
    groom_calls = [
        messages
        for messages in model.calls
        if any("Current chunk:" in str(getattr(m, "content", "")) for m in messages)
    ]
    assert len(groom_calls) == 1
    messages = groom_calls[0]
    assert isinstance(messages[0], SystemMessage)
    assert "Relevant file memories for this task" in messages[1].content
    assert "src/export/csv_exporter.py" in messages[1].content
    assert "Current chunk:" in messages[2].content


def test_cli_entrypoint_reads_stdin_and_writes_json():
    model = _scripted_model(two_chunks=False)
    stdin = io.StringIO("Add CSV export\n")
    stdout = io.StringIO()
    rc = main(
        ["--project", "proj-1"],
        stdin=stdin,
        stdout=stdout,
        model=model,
        memory_manager_model=MemoryManagerStub(),
    )
    assert rc == 0
    payload = json.loads(stdout.getvalue())
    assert payload["ok"] is True
    assert len(payload["results"]) == 1
    assert payload["results"][0]["id"] == "task-001"


def test_cli_entrypoint_errors_when_stdin_empty():
    stdin = io.StringIO("   \n")
    stdout = io.StringIO()
    rc = main(["--project", "proj-1"], stdin=stdin, stdout=stdout, model=None)
    assert rc == 1
    payload = json.loads(stdout.getvalue())
    assert payload["ok"] is False
    assert "no prompt" in payload["error"]
