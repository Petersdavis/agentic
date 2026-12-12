"""Tests for the production memory subsystem: parsing, quantized E5 + sqlite-vec retrieval,
minimal-context memory agent CREATE/UPDATE/NOOP curation, and orchestrator prompt injection.
"""

from __future__ import annotations

import json
import math
import subprocess
import tempfile
from pathlib import Path

import pytest

from graph import create_orchestrator_graph
from memory import (
    E5BaseV2QuantizedEmbedder,
    MemorySubsystem,
    format_memories_for_prompt,
     get_default_embedder,
    parse_structured_memories_from_logs,
)
from memory_agent import (
    MemoryCurationDecision,
    MinimalContextMemoryAgent,
    build_minimal_curation_prompt,
)
from nodes.worker import build_worker_task_prompt
from telemetry import init_telemetry, set_telemetry
from tools import get_coder_tools
from workspace import EphemeralWorkspace, WorkspaceManager


def test_parse_structured_memories_from_worker_logs():
    sample_log = """
[2026-12-01 22:10:00] [WORKER] Starting work on 'task-1' (Attempt 1).
Ran initial exploration and tests.
[2026-12-01 22:10:05] [WORKER] [MEMORY] {"category": "convention", "summary": "Target ./tests in pytest", "content": "Always run pdm run pytest ./tests so subprojects under projects/ are not collected.", "tags": ["pytest", "pdm"]}
Normal log line that should be ignored.
MEMORY_DISCOVERY: {"category": "gotcha", "content": "SQLite foreign_keys PRAGMA defaults to OFF per connection and must be enabled explicitly.", "tags": ["sqlite"]}
```memory
{
  "category": "architecture",
  "summary": "Orchestrator-only memory injection",
  "content": "Workers never query the memory DB directly; planner injects retrieved memories into task prompts.",
  "scope": "global",
  "tags": ["langgraph", "memory"]
}
```
[MEMORY] {"category": "convention", "content": "Always run pdm run pytest ./tests so subprojects under projects/ are not collected."}
"""
    parsed = parse_structured_memories_from_logs(sample_log)
    # Duplicate entry at bottom should be deduplicated -> 3 unique candidates
    assert len(parsed) == 3

    assert parsed[0].category == "convention"
    assert "pdm run pytest ./tests" in parsed[0].content
    assert parsed[0].tags == ["pytest", "pdm"]

    assert parsed[1].category == "gotcha"
    assert "foreign_keys PRAGMA" in parsed[1].content

    assert parsed[2].category == "architecture"
    assert parsed[2].scope == "global"
    assert "planner injects retrieved memories" in parsed[2].content


def test_quantized_e5_embedder_and_sqlite_vec_semantic_search(tmp_path: Path):
    embedder = get_default_embedder()
    assert isinstance(embedder, E5BaseV2QuantizedEmbedder)
    assert embedder.model_name == "intfloat/e5-base-v2"
    assert embedder.quantization == "int8"
    assert embedder.dimensions == 768

    q_vec = embedder.embed_query("sqlite wal mode and foreign key pragmas")
    assert len(q_vec) == 768
    norm = math.sqrt(sum(x * x for x in q_vec))
    assert pytest.approx(norm, rel=1e-4) == 1.0

    subsystem = MemorySubsystem(db_path=tmp_path / "vec_memory.db", embedder=embedder)
    assert subsystem.sqlite_vec_enabled is True

    m_sqlite = subsystem.store_memory(
        "Enable PRAGMA journal_mode=WAL and PRAGMA foreign_keys=ON on every SQLite connection.",
        project="agentic",
        category="convention",
        tags=["sqlite", "wal"],
    )
    subsystem.store_memory(
        "Use CSS Modules (.module.css) for locally scoped component styles in Vite and Next.js.",
        project="agentic",
        category="convention",
        tags=["css", "frontend"],
    )
    m_global = subsystem.store_memory(
        "Offload blocking file I/O in async Tokio Rust services using tokio::task::spawn_blocking.",
        project="other-proj",
        scope="global",
        category="gotcha",
        tags=["rust", "tokio"],
    )
    subsystem.store_memory(
        "Private discovery belonging exclusively to another unrelated project.",
        project="isolated-proj",
        scope="project",
        category="discovery",
    )

    # Confirm vec0 virtual table is materialized in SQLite
    with subsystem.store.connection() as conn:
        row = conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE name = 'memory_vec_768';"
        ).fetchone()
        assert row is not None
        assert "vec0" in str(row["sql"]).lower()

    # Semantic search ranks the SQLite memory #1 for a database configuration query
    hits = subsystem.search_similar(
        "how should database connections configure journaling and foreign keys in sqlite",
        project="agentic",
        top_k=3,
    )
    assert len(hits) >= 2
    assert hits[0]["id"] == m_sqlite["id"]
    assert hits[0]["similarity"] > hits[1]["similarity"]

    # Global memory from other-proj is visible, while isolated-proj's project-scoped memory is excluded
    rust_hits = subsystem.search_similar(
        "avoid blocking threads inside async tokio tasks in rust",
        project="agentic",
        top_k=3,
    )
    returned_ids = {h["id"] for h in rust_hits}
    assert m_global["id"] in returned_ids
    assert all(h["project"] != "isolated-proj" for h in rust_hits)


def test_minimal_context_memory_agent_create_update_and_noop(tmp_path: Path):
    embedder = get_default_embedder()
    subsystem = MemorySubsystem(db_path=tmp_path / "agent_curation.db", embedder=embedder)

    captured_prompts: list[str] = []

    def tracking_decision_passthrough(cand, neighbors, minimal_prompt):
        captured_prompts.append(minimal_prompt)
        return None  # Delegate to deterministic semantic reconciler

    agent = MinimalContextMemoryAgent(
        subsystem,
        top_k=3,
        update_threshold=0.84,
        duplicate_threshold=0.988,
        decision_fn=tracking_decision_passthrough,
    )

    # 1. Novel discovery -> CREATE
    log_pass_1 = (
        '[MEMORY] {"category": "test", "summary": "Target ./tests in pytest", '
        '"content": "Run pytest against ./tests from the root repo so subprojects are skipped.", '
        '"tags": ["pytest"]}'
    )
    res_1 = agent.ingest_logs(log_pass_1, project="agentic", task_id="task-a", attempt=1)
    assert len(res_1) == 1
    assert res_1[0].action == "CREATE"
    mem_id = res_1[0].memory_id
    assert res_1[0].version == 1

    # Verify minimal prompt contains ONLY candidate + nearest neighbors (no repo code/diffs)
    assert "CANDIDATE MEMORY:" in captured_prompts[-1]
    assert "NEAREST EXISTING MEMORIES:" in captured_prompts[-1]

    # 2. Exact / near-exact duplicate -> NOOP (version stays 1, provenance appended)
    res_dup = agent.ingest_logs(log_pass_1, project="agentic", task_id="task-b", attempt=1)
    assert len(res_dup) == 1
    assert res_dup[0].action == "NOOP"
    assert res_dup[0].memory_id == mem_id
    assert res_dup[0].version == 1
    assert len(subsystem.store.get_provenance(mem_id)) == 2

    # 3. Closely related refinement -> UPDATE (version increments 1 -> 2, lineage recorded)
    log_refinement = (
        '[MEMORY] {"category": "test", "summary": "Use pdm run pytest ./tests", '
        '"content": "Run pdm run pytest ./tests from the root repo so subproject tests under projects/ are skipped.", '
        '"tags": ["pytest", "pdm"]}'
    )
    res_upd = agent.ingest_logs(log_refinement, project="agentic", task_id="task-c", attempt=1)
    assert len(res_upd) == 1
    assert res_upd[0].action == "UPDATE"
    assert res_upd[0].memory_id == mem_id
    assert res_upd[0].version == 2

    updated_mem = subsystem.store.get_memory(mem_id)
    assert updated_mem is not None
    assert "pdm run pytest ./tests" in updated_mem["content"]
    assert set(updated_mem["tags"]) == {"pytest", "pdm"}

    lineage = subsystem.store.get_lineage(mem_id)
    assert [entry["operation"] for entry in lineage] == ["create", "update"]
    assert lineage[1]["previous_version"] == 1
    assert lineage[1]["new_version"] == 2

    # 4. Explicit LLM/callback UPDATE decision check
    def custom_llm_decision(cand, neighbors, prompt):
        return MemoryCurationDecision(
            action="UPDATE",
            target_memory_id=neighbors[0]["id"],
            category="convention",
            summary="Canonical root test command",
            content="Canonical root test command: `pdm run pytest ./tests`.",
            tags=["pytest", "pdm", "ci"],
            reason="Consolidated phrasing via curator decision.",
            similarity_score=neighbors[0]["similarity"],
        )

    agent_with_llm = MinimalContextMemoryAgent(subsystem, decision_fn=custom_llm_decision)
    res_llm = agent_with_llm.ingest_logs(
        '[MEMORY] {"category": "convention", "content": "Always invoke pdm run pytest ./tests in CI."}',
        project="agentic",
        task_id="task-d",
    )
    assert res_llm[0].action == "UPDATE"
    assert res_llm[0].version == 3


def test_worker_prompt_injection_and_end_to_end_graph_memory_flow():
    # 1. Verify worker has NO memory tools (retrieval/injection stays strictly at orchestrator level)
    coder_tool_names = {t.name for t in get_coder_tools()}
    assert not any("memory" in name.lower() for name in coder_tool_names)

    cache_root = Path.home() / ".cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache_root) as tmpdir:
        repo_dir = Path(tmpdir) / "agentic_mem_e2e"
        repo_dir.mkdir()
        subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "agent@example.com"], cwd=repo_dir, check=True)
        subprocess.run(["git", "config", "user.name", "Test Agent"], cwd=repo_dir, check=True)
        (repo_dir / "README.md").write_text("# Memory E2E\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True)
        subprocess.run(["git", "commit", "-m", "Initial commit"], cwd=repo_dir, check=True, capture_output=True)

        plan_dir = repo_dir / "plan"
        plan_dir.mkdir()
        from plan_store import PlanStore

        ps = PlanStore(db_path=plan_dir / "orchestrator.db")
        plan_id = "agentic-mem-e2e"
        ps.upsert_plan(plan_id, project=repo_dir.name)
        ps.replace_plan_tasks(
            plan_id,
            [
                {
                    "id": "setup-sqlite-pragmas",
                    "title": "Configure SQLite Connection Pragmas",
                    "status": "pending",
                    "depends_on": [],
                    "requirements": ["Configure SQLite WAL mode and foreign keys"],
                    "context": ["db.py"],
                    "notes": "",
                },
                {
                    "id": "implement-sqlite-queries",
                    "title": "Implement SQLite Repository Queries",
                    "status": "pending",
                    "depends_on": ["setup-sqlite-pragmas"],
                    "requirements": ["Write SQLite connection and query helpers respecting pragmas"],
                    "context": ["db.py", "queries.py"],
                    "notes": "",
                },
            ],
        )
        init_telemetry(plan_dir / "logs")

        observed_prompts: dict[str, str] = {}
        observed_memory_context: dict[str, str] = {}

        def runner_emitting_and_consuming_memory(ws: EphemeralWorkspace, spec: dict, attempts: int, feedback: str) -> str:
            tid = spec["id"]
            prompt = build_worker_task_prompt(
                task_id=tid,
                task_spec=spec,
                ws=ws,
                repo_root=repo_dir,
                feedback=feedback,
                memory_context=spec.get("memory_context", ""),
            )
            observed_prompts[tid] = prompt
            observed_memory_context[tid] = spec.get("memory_context", "")
            if tid == "setup-sqlite-pragmas":
                (ws.worktree_path / "db.py").write_text("PRAGMAS = ['WAL', 'foreign_keys=ON']\n", encoding="utf-8")
                return (
                    "Tests passed.\n"
                    '[MEMORY] {"category": "convention", "summary": "SQLite WAL + FK pragmas", '
                    '"content": "Every SQLite connection in db.py must enable PRAGMA journal_mode=WAL and PRAGMA foreign_keys=ON.", '
                    '"tags": ["sqlite", "pragma"]}'
                )
            else:
                (ws.worktree_path / "queries.py").write_text("def fetch_all(): return []\n", encoding="utf-8")
                return "Queries verified and all unit tests passed."

        mgr = WorkspaceManager(repo_root=repo_dir)
        app = create_orchestrator_graph(
            repo_root=repo_dir,
            plan_id=plan_id,
            store=ps.store,
            workspace_manager=mgr,
            validation_runner=runner_emitting_and_consuming_memory,
        )

        final_state = app.invoke({"logs": []})
        assert final_state.get("review_status") == "COMPLETED"

        # Task 1 had empty store -> no injected memories
        assert "ORCHESTRATOR-INJECTED PROJECT MEMORIES" not in observed_prompts["setup-sqlite-pragmas"]

        # Task 2 received the memory discovered during Task 1 via orchestrator-level
        # injection.  The planner still retrieves memories into ``memory_context``;
        # the generic ``workspace_edit`` verb renders that state slice into the
        # prompt it hands to the workspace service.
        assert "PRAGMA journal_mode=WAL" in observed_memory_context["implement-sqlite-queries"]

        # Verify worker.log recorded the structured discovery emitted by the worker.
        worker_log = (plan_dir / "logs" / "worker.log").read_text(encoding="utf-8")
        assert "[MEMORY]" in worker_log

        set_telemetry(None)
