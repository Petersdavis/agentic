"""Tests for the standalone task grooming LangGraph pipeline."""

from __future__ import annotations

import io
import json
import sys
import threading
import time
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from langchain_core.language_models.chat_models import BaseChatModel  # noqa: E402
from langchain_core.messages import AIMessage, SystemMessage  # noqa: E402
from langchain_core.outputs import ChatGeneration, ChatResult  # noqa: E402

from pipelines.base import parse_json_response  # noqa: E402
from pipelines.task_groomer import (  # noqa: E402
    TaskGroomer,
    main,
    merge_task,
    normalize_chunks,
    run_pipeline,
)
from storage.sqlite import SqliteStore  # noqa: E402
from storage.task_store import PlanStore  # noqa: E402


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
        persist_tasks=False,
    )
    assert output["ok"] is True
    tasks = output["results"]
    assert [t["id"] for t in tasks] == ["task-001", "task-002"]
    assert [t["order"] for t in tasks] == [1, 2]

    first, second = tasks
    assert first["status"] == "review"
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
        persist_tasks=False,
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
        persist_tasks=False,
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
        persist_tasks=False,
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
        persist_tasks=False,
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


def test_cli_entrypoint_reads_stdin_and_writes_json(telemetry):
    model = _scripted_model(two_chunks=False)
    stdin = io.StringIO("Add CSV export\n")
    stdout = io.StringIO()
    rc = main(
        ["--project", "proj-1"],
        stdin=stdin,
        stdout=stdout,
        model=model,
        memory_manager_model=MemoryManagerStub(),
        persist_tasks=False,
        telemetry=telemetry,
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


def _registered_store():
    """Return an in-memory store with the ``proj-1`` project registered.

    ``plans.project`` is a foreign key to ``projects(id)``
    (docs/decisions/0007-plans-project-foreign-key.md), so the project must
    exist before the groomer commits tasks to its plan.
    """
    from storage.projects import ProjectRepository

    store = SqliteStore(":memory:")
    ProjectRepository(store).register_project("proj-1", ".")
    return store


def test_run_pipeline_commits_groomed_tasks_in_review_status():
    store = _registered_store()
    model = _scripted_model()
    output = run_pipeline(
        "Add CSV export",
        "proj-1",
        model=model,
        memory_manager_model=MemoryManagerStub(),
        store=store,
    )
    assert output["ok"] is True

    plans = PlanStore(store)
    assert plans.get_plan("proj-1") is not None
    stored = plans.list_tasks("proj-1")
    assert [task["id"] for task in stored] == ["task-001", "task-002"]
    assert [task["status"] for task in stored] == ["review", "review"]
    assert stored[1]["depends_on"] == ["task-001"]
    # Groomed detail beyond the core columns is preserved in metadata.
    assert stored[1]["files_to_create"] == [
        {"path": "src/task-002.py", "purpose": "impl"}
    ]


def test_grooming_a_plan_twice_does_not_overwrite_the_first_pass():
    """Regression: labels are allocated from the plan, never restarted at 001.

    The chunker numbers its chunks from ``task-001``, and a second grooming
    pass into the same plan used to reuse those labels and overwrite the tasks
    the first pass had already committed.
    """
    store = _registered_store()
    first = run_pipeline(
        "Add CSV export",
        "proj-1",
        model=_scripted_model(),
        memory_manager_model=MemoryManagerStub(),
        store=store,
    )
    assert first["ok"] is True
    assert [task["id"] for task in first["results"]] == ["task-001", "task-002"]

    second = run_pipeline(
        "Add CSV export",
        "proj-1",
        model=_scripted_model(),
        memory_manager_model=MemoryManagerStub(),
        store=store,
    )
    assert second["ok"] is True
    assert [task["id"] for task in second["results"]] == ["task-003", "task-004"]

    stored = PlanStore(store).list_tasks("proj-1")
    assert [task["id"] for task in stored] == [
        "task-001",
        "task-002",
        "task-003",
        "task-004",
    ]
    # The second pass's task depends on a task from the second pass, not on
    # the same-labelled task from the first.
    second_pair = {task["id"]: task for task in stored}
    assert second_pair["task-004"]["depends_on"] == ["task-003"]
    assert second_pair["task-002"]["depends_on"] == ["task-001"]
    # Appended, not interleaved with the first pass's positions.
    assert [task["position"] for task in stored] == [0, 1, 2, 3]


def test_merge_task_without_a_label_map_keeps_the_chunk_handle():
    """persist_tasks=False has no plan store, so the chunk handle is the id."""
    task = merge_task(CHUNK_ONE, None)
    assert task["id"] == "task-001"


def test_run_pipeline_rejects_nonpositive_concurrency():
    with pytest.raises(ValueError):
        run_pipeline(
            "Add CSV export",
            "proj-1",
            store=SqliteStore(":memory:"),
            max_concurrency=0,
        )


def _gated_groom_model(
    *, gate: threading.Event, events: list
) -> ScriptedModel:
    """Build a model that blocks task-002 until task-001 has been committed."""

    class _GatedGroomModel(ScriptedModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            prompt_text = " ".join(
                str(getattr(message, "content", message)) for message in messages
            )
            current = prompt_text.split("Current chunk:", 1)[-1].split(
                "Other chunks", 1
            )[0]
            chunk_id = None
            for candidate in ("task-001", "task-002"):
                if f'"id": "{candidate}"' in current:
                    chunk_id = candidate
                    break
            if chunk_id == "task-002":
                gate.wait(timeout=5)
            response = super()._generate(messages, stop, run_manager, **kwargs)
            if chunk_id:
                events.append(f"respond:{chunk_id}")
            return response

    return _GatedGroomModel(
        responses=[_fenced(BRIEF), _fenced([CHUNK_ONE, CHUNK_TWO])],
        routed_responses=_scripted_model().routed_responses,
    )


class _TrackingGroomer(TaskGroomer):
    """Records commit order alongside the model's response order."""

    def __init__(self, *args, events=None, gate=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.events = events if events is not None else []
        self.gate = gate

    def _commit_task(self, plan_id, task):
        super()._commit_task(plan_id, task)
        self.events.append(f"commit:{task['id']}")
        if task["id"] == "task-001" and self.gate is not None:
            self.gate.set()


def test_groom_commits_each_task_as_it_returns():
    gate = threading.Event()
    events: list = []
    model = _gated_groom_model(gate=gate, events=events)
    groomer = _TrackingGroomer(
        model=model,
        memory_manager_model=MemoryManagerStub(),
        store=_registered_store(),
        events=events,
        gate=gate,
    )
    output = groomer.run("Add CSV export", "proj-1")
    assert output["ok"] is True
    assert gate.is_set()

    respond_one = events.index("respond:task-001")
    commit_one = events.index("commit:task-001")
    respond_two = events.index("respond:task-002")
    commit_two = events.index("commit:task-002")
    assert respond_one < commit_one < respond_two < commit_two


def _concurrency_model(
    *, state: dict, responses: list, routed_responses: dict
) -> ScriptedModel:
    """Build a model that delays groom calls and records peak concurrency."""

    class _ConcurrencyModel(ScriptedModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            prompt_text = " ".join(
                str(getattr(message, "content", message)) for message in messages
            )
            if "Current chunk:" not in prompt_text:
                return super()._generate(messages, stop, run_manager, **kwargs)

            lock = state["lock"]
            with lock:
                state["active"] += 1
                state["max_active"] = max(
                    state["max_active"], state["active"]
                )
            try:
                time.sleep(0.15)
                return super()._generate(messages, stop, run_manager, **kwargs)
            finally:
                with lock:
                    state["active"] -= 1

    return _ConcurrencyModel(
        responses=responses,
        routed_responses=routed_responses,
    )


def _eight_chunks() -> list:
    chunks = []
    for index in range(1, 9):
        chunk = dict(CHUNK_ONE)
        chunk.update(
            {
                "id": f"task-{index:03d}",
                "title": f"Chunk {index}",
                "summary": f"Chunk summary {index}",
                "order": index,
                "depends_on": [],
                "inputs": [],
                "outputs": [
                    {
                        "artifact": f"artifact-{index}",
                        "location": f"docs/decisions/{index:04d}.md",
                    }
                ],
            }
        )
        chunks.append(chunk)
    return chunks


def test_groom_processes_at_most_five_chunks_concurrently():
    chunks = _eight_chunks()
    routed = {}
    for chunk in chunks:
        routed[chunk["id"]] = _fenced(
            {
                "id": chunk["id"],
                "title": f"Groomed {chunk['id']}",
                "summary": chunk["summary"],
                "requirements": [f"req {chunk['id']}"],
                "acceptance_criteria": [f"accept {chunk['id']}"],
                "api": [],
                "files_to_create": [],
                "files_to_modify": [],
                "tests": [],
                "notes": "",
            }
        )
    state = {
        "lock": threading.Lock(),
        "active": 0,
        "max_active": 0,
    }
    model = _concurrency_model(
        state=state,
        responses=[_fenced(BRIEF), _fenced(chunks)],
        routed_responses=routed,
    )
    output = run_pipeline(
        "Add CSV export",
        "proj-1",
        model=model,
        memory_manager_model=MemoryManagerStub(),
        store=_registered_store(),
    )
    assert output["ok"] is True
    assert len(output["results"]) == 8
    assert state["max_active"] == 5
