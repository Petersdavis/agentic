"""Tests for the SQLite project registry, pending-task summaries, and interactive planning handoff."""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path

from graph import create_orchestrator_graph
from main import (
    resolve_or_select_project,
    run_cli,
)
from planning_agent import PlanningAgent
from project_registry import (
    ProjectRegistry,
    format_pending_tasks_summary,
)
from telemetry import set_telemetry


def _init_git_repo(repo_dir: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "agent@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test Agent"], cwd=repo_dir, check=True)
    (repo_dir / "README.md").write_text("# Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)


def test_project_registry_discovery_creation_and_pending_summary(tmp_path: Path):
    ws_root = tmp_path / "workspace"
    (ws_root / "plan").mkdir(parents=True)

    proj_a = ws_root / "projects" / "alpha"
    (proj_a / "plan").mkdir(parents=True)

    registry = ProjectRegistry(workspace_root=ws_root)
    assert "projects" in set(registry.store.list_tables())

    discovered = registry.discover_projects(include_root=True)
    names = [p["name"] for p in discovered]
    assert "alpha" in names
    assert "workspace" in names

    registry.plan_store.replace_plan_tasks(
        "alpha",
        [
            {
                "id": "alpha-1",
                "title": "Done prerequisite",
                "phase": "p1",
                "status": "done",
                "requirements": ["Setup base"],
                "context": [],
                "depends_on": [],
            },
            {
                "id": "alpha-2",
                "title": "Ready pending task",
                "phase": "p1",
                "status": "pending",
                "requirements": ["Add API endpoint"],
                "context": ["api.py"],
                "depends_on": ["alpha-1"],
            },
            {
                "id": "alpha-3",
                "title": "Blocked pending task",
                "phase": "p2",
                "status": "pending",
                "requirements": ["Add integration client"],
                "context": ["client.py"],
                "depends_on": ["alpha-2"],
            },
        ],
    )

    refreshed = registry.list_projects()
    alpha_entry = next(p for p in refreshed if p["name"] == "alpha")
    assert alpha_entry["pending_count"] == 2
    assert alpha_entry["done_count"] == 1

    pending = registry.get_pending_tasks("alpha")
    assert len(pending) == 2
    assert pending[0]["id"] == "alpha-2"
    assert pending[0]["ready"] is True
    assert pending[1]["id"] == "alpha-3"
    assert pending[1]["ready"] is False
    assert pending[1]["unmet_dependencies"] == ["alpha-2"]

    summary = format_pending_tasks_summary(pending)
    assert "[READY] alpha-2" in summary
    assert "[WAITING ON: alpha-2] alpha-3" in summary

    created = registry.create_project("Beta Web", description="Frontend dashboard")
    assert created["id"] == "beta-web"
    assert Path(created["path"]).is_dir()
    assert registry.plan_store.get_plan("beta-web") is not None


def test_interactive_project_selection_and_new_project_creation(tmp_path: Path):
    ws_root = tmp_path / "ws"
    (ws_root / "projects" / "svc").mkdir(parents=True)
    registry = ProjectRegistry(workspace_root=ws_root)

    outputs: list[str] = []
    inputs = iter(["1"])
    selected = resolve_or_select_project(
        registry,
        None,
        interactive=True,
        input_fn=lambda _: next(inputs),
        output_fn=outputs.append,
    )
    assert selected["name"] == "svc"

    inputs_create = iter(["c", "Gamma CLI", "CLI tool project"])
    created = resolve_or_select_project(
        registry,
        None,
        interactive=True,
        input_fn=lambda _: next(inputs_create),
        output_fn=outputs.append,
    )
    assert created["id"] == "gamma-cli"
    assert created["name"] == "Gamma CLI"
    assert any(p["id"] == "gamma-cli" for p in registry.list_projects())


def test_planning_agent_intent_translation_and_persistence(tmp_path: Path):
    ws_root = tmp_path / "ws_plan"
    registry = ProjectRegistry(workspace_root=ws_root)
    proj = registry.create_project("orders-api", description="Order management service")
    agent = PlanningAgent(registry.plan_store)

    proposed = agent.generate_plan_entries(
        "Create SQLite schema in models.py; then implement REST handlers in routes.py",
        proj,
    )
    saved = agent.commit_plan_entries(proj, proposed)

    assert len(saved) == 2
    assert saved[0]["depends_on"] == []
    assert saved[1]["depends_on"] == [saved[0]["id"]]
    assert saved[0]["context"] == []
    assert saved[1]["context"] == []
    assert "database schema" in saved[0]["requirements"][0].lower()
    assert saved[0]["notes"]

    pending_in_db = registry.get_pending_tasks("orders-api")
    assert [t["id"] for t in pending_in_db] == [saved[0]["id"]]


def test_groomed_task_is_redrafted_from_human_feedback(tmp_path: Path):
    ws_root = tmp_path / "ws_review"
    registry = ProjectRegistry(workspace_root=ws_root)
    proj = registry.create_project("docs-agent", description="Documentation helper")
    agent = PlanningAgent(registry.plan_store)

    draft_task = {
        "id": "repo-ingestion-agent",
        "title": "Develop Repository Ingestion Agent",
        "phase": "development",
        "status": "pending",
        "requirements": [
            "Agent can collect all files and folders in a repository",
            "Agent can extract full paths, dependencies, exports, and summaries",
        ],
        "context": ["**"],
        "depends_on": [],
        "notes": "",
    }

    prompts = iter([
        "Can you specify the filepath of the new ingestion_agent and can you specify that the agent is executable from the cli entrypoint main.py. At this stage it should simply collect files and folders, log a count of the ingested quantity, and return.",
        "accept",
    ])

    reviewed, accepted = agent._review_groomed_task(
        draft_task,
        project=proj,
        user_intent="Build repository ingestion support",
        request_memories=[],
        input_fn=lambda _: next(prompts),
        output_fn=lambda _: None,
        existing_tasks=[],
    )

    assert accepted is True
    assert reviewed["id"] == draft_task["id"]
    assert reviewed["title"] == draft_task["title"]
    assert reviewed["requirements"] == draft_task["requirements"]
    assert "Apply human feedback" not in json.dumps(reviewed)
    assert "ingestion_agent" in reviewed["notes"]
    assert "main.py" in reviewed["notes"] or "main.py" in reviewed["context"]


def test_cli_interactive_planning_handoff_into_orchestrator_execution():
    cache_root = Path.home() / ".cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache_root) as tmpdir:
        ws_root = Path(tmpdir) / "cli_handoff_ws"
        (ws_root / "projects").mkdir(parents=True)

        user_inputs = iter(
            [
                "c",  # create new project
                "calculator",  # project name
                "Simple arithmetic module",  # description
                "2",  # enter interactive planning flow
                "Create add helper in calc.py; then add subtract helper in calc.py",
                "accept",  # save proposed tasks / finish planning
                "y",  # begin orchestrator execution now
                "accept",  # human_review approval inside LangGraph
            ]
        )
        cli_output: list[str] = []

        def graph_factory_with_mock_writer(**kwargs):
            def mock_writer(ws, spec, attempts, feedback):
                target = ws.worktree_path / f"{spec['id']}.txt"
                target.write_text(f"completed {spec['id']}\n", encoding="utf-8")
                return "All unit tests passed."

            return create_orchestrator_graph(validation_runner=mock_writer, **kwargs)

        final_state = run_cli(
            argv=[],
            workspace_root=ws_root,
            input_fn=lambda _: next(user_inputs),
            output_fn=cli_output.append,
            graph_factory=graph_factory_with_mock_writer,
            force_interactive=True,
        )

        assert final_state.get("review_status") == "COMPLETED"
        proj_info = final_state["selected_project"]
        assert proj_info["id"] == "calculator"

        registry = ProjectRegistry(workspace_root=ws_root)
        assert registry.get_pending_tasks("calculator") == []
        all_tasks = registry.plan_store.list_tasks("calculator")
        assert len(all_tasks) == 2
        assert all(t["status"] == "done" for t in all_tasks)
        set_telemetry(None)
