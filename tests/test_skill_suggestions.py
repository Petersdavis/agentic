"""Tests for curated local worker skill inference and orchestrator logging."""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path

from graph import create_orchestrator_graph
from skills import (
    format_skill_suggestions_log,
    load_curated_skills,
    suggest_skills_for_task,
)
from telemetry import set_telemetry
from workspace import WorkspaceManager


def test_load_curated_skills_from_local_markdown_files():
    catalog = load_curated_skills()
    skill_ids = {s.skill_id for s in catalog}
    assert {"sqlite", "rust", "typescript", "css-frontend", "seo"}.issubset(skill_ids)
    for item in catalog:
        assert item.file_path.is_file()
        assert len(item.title) > 0


def test_skill_suggestion_selection_and_word_boundary_precision():
    # 1. SQLite task
    sqlite_suggestions = suggest_skills_for_task(
        {
            "id": "db-wal-migration",
            "title": "Enable SQLite WAL Mode and Foreign Keys",
            "requirements": ["Configure PRAGMA journal_mode=WAL on sqlite3 connections"],
            "context": [".shared_orchestrator/store.py"],
        }
    )
    assert [s.skill_id for s in sqlite_suggestions] == ["sqlite"]

    # 2. Async Rust task
    rust_suggestions = suggest_skills_for_task(
        {
            "id": "async-worker-pool",
            "title": "Implement Tokio Async Task Pool",
            "requirements": ["Use bounded channels and spawn_blocking in Rust crate"],
            "context": ["src/pool.rs", "Cargo.toml"],
        }
    )
    assert [s.skill_id for s in rust_suggestions] == ["rust"]

    # 3. Multi-skill Frontend (TypeScript + CSS Modules + SEO)
    web_suggestions = suggest_skills_for_task(
        {
            "id": "landing-page-seo",
            "title": "Build Next.js Landing Page with OpenGraph Metadata and Scoped Styles",
            "requirements": [
                "Implement generateMetadata with canonical URL and sitemap.ts",
                "Style hero card using CSS Modules",
            ],
            "context": ["app/page.tsx", "app/Hero.module.css", "app/sitemap.ts"],
        }
    )
    suggested_ids = {s.skill_id for s in web_suggestions}
    assert {"typescript", "css-frontend", "seo"}.issubset(suggested_ids)

    # 4. Generic task with words like "tests" and "trust" must NOT false-match "ts" or "rust"
    generic_suggestions = suggest_skills_for_task(
        {
            "id": "generic-math-helper",
            "title": "Add Zero-Trust Checksum Helper and Unit Tests",
            "requirements": ["Implement SHA-256 helper in utils.py and run unit tests"],
            "context": ["utils.py", "tests/test_utils.py"],
        }
    )
    assert generic_suggestions == []
    assert "none matched" in format_skill_suggestions_log("generic-math-helper", generic_suggestions)


def test_orchestrator_logs_suggested_skills_during_graph_execution():
    cache_root = Path.home() / ".cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache_root) as tmpdir:
        repo_dir = Path(tmpdir) / "skills_repo"
        repo_dir.mkdir()
        subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "agent@example.com"], cwd=repo_dir, check=True)
        subprocess.run(["git", "config", "user.name", "Test Agent"], cwd=repo_dir, check=True)
        (repo_dir / "README.md").write_text("# Skills Logging Test\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)

        plan_dir = repo_dir / "plan"
        plan_dir.mkdir()
        progress_file = plan_dir / "progress.json"
        progress_file.write_text(
            json.dumps(
                {
                    "project": "skills-demo",
                    "tasks": [
                        {
                            "id": "rust-sqlite-bridge",
                            "title": "Persist Tokio Events to SQLite",
                            "status": "pending",
                            "depends_on": [],
                            "requirements": ["Use rusqlite with WAL pragma inside Tokio service"],
                            "context": ["src/db.rs"],
                            "notes": "",
                        }
                    ],
                },
                indent=2,
            ),
            encoding="utf-8",
        )

        observed_task_specs: list[dict] = []

        def mock_writer(ws, spec, attempts, feedback):
            observed_task_specs.append(spec)
            (ws.worktree_path / "src_db_done.txt").write_text("ok\n", encoding="utf-8")
            return "Tests passed."

        mgr = WorkspaceManager(repo_root=repo_dir)
        app = create_orchestrator_graph(
            repo_root=repo_dir,
            progress_file=progress_file,
            workspace_manager=mgr,
            validation_runner=mock_writer,
        )
        final_state = app.invoke({"logs": []})
        assert final_state.get("review_status") == "COMPLETED"

        # Verify no skills database table was introduced (curated local files remain source of truth)
        from store import OrchestratorStore

        db = OrchestratorStore(db_path=plan_dir / "orchestrator.db")
        assert not any("skill" in tbl.lower() for tbl in db.list_tables())

        # Verify orchestrator inferred both 'rust' and 'sqlite' before worker execution
        assert len(observed_task_specs) == 1
        inferred = set(observed_task_specs[0].get("suggested_skills", []))
        assert {"rust", "sqlite"}.issubset(inferred)

        # Verify orchestration logs captured the skill suggestions
        orch_log = (plan_dir / "logs" / "orchestrator.log").read_text(encoding="utf-8")
        worker_log = (plan_dir / "logs" / "worker.log").read_text(encoding="utf-8")
        assert "[Skill Suggestions] Task 'rust-sqlite-bridge': suggested [" in orch_log
        assert "rust" in orch_log and "sqlite" in orch_log
        assert "Orchestrator-Suggested Skills:" in worker_log
        set_telemetry(None)
