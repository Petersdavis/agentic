"""Documentation check for ADR 0002 (run board delivery and refresh strategy).

This test imports no runtime modules and writes no files: it reads
``docs/decisions/0002-run-board-ui.md`` as text and asserts that the decision
record still states the wiring, access mode, refresh, elapsed-time and
staleness rules that downstream tasks (task-009, task-010, task-011) cite.
"""

from __future__ import annotations

from pathlib import Path

ADR_PATH = Path(__file__).resolve().parents[1] / "docs" / "decisions" / "0002-run-board-ui.md"

REQUIRED_HEADINGS = (
    "## 1. UI delivery mechanism and entrypoint wiring",
    "## 2. Read-only SQLite access",
    "## 3. Live refresh",
    "## 4. Elapsed time for active runs",
    "## 5. Stale-running detection",
    "## 6. Constraints (no LLM, no writes)",
)


def _read_adr() -> str:
    assert ADR_PATH.is_file(), f"missing decision record: {ADR_PATH}"
    return ADR_PATH.read_text(encoding="utf-8")


def test_adr_exists_and_has_title():
    text = _read_adr()
    assert text.startswith("# 0002 \u2014 "), "H1 must be '# 0002 \u2014 <title>'"


def test_required_headings_present_verbatim_as_level_two_headings():
    text = _read_adr()
    lines = text.splitlines()
    for heading in REQUIRED_HEADINGS:
        assert heading in lines, f"missing verbatim heading: {heading!r}"


def test_delivery_mechanism_and_cli_wiring():
    text = _read_adr()
    assert "prompt_toolkit" in text
    assert "run-board" in text
    assert "src/cli/cli.py" in text
    assert "parse_command" in text
    assert "src/ui/run_board.py" in text
    assert (
        "run_run_board(db_path=None, refresh_interval=1.0, stale_after=120.0, once=False) -> int"
        in text
    )
    # The local web process alternative must be explicitly rejected.
    assert "local web process" in text
    assert "Rejected" in text or "rejected" in text


def test_four_cli_flags_with_defaults():
    text = _read_adr()
    for flag in ("--db", "--refresh-interval", "--stale-after", "--once"):
        assert flag in text, f"missing flag: {flag}"
    assert "1.0" in text
    assert "120.0" in text
    # Missing database is a detection path with a zero exit code.
    assert "exit 0" in text or "exit `0`" in text


def test_database_path_resolution_rule_recorded():
    text = _read_adr()
    assert "resolve_db_path" in text
    assert "AGENTIC_DB_PATH" in text
    assert "db/agentic.db" in text
    assert ":memory:" in text


def test_read_only_sqlite_access():
    text = _read_adr()
    assert "mode=ro" in text
    assert "uri=True" in text
    assert "timeout=0.1" in text
    assert "PRAGMA query_only=ON" in text
    assert "a missing database file is never created" in text
    # Write pragmas are forbidden.
    assert "journal_mode=WAL" in text
    assert "PRAGMA optimize" in text


def test_live_refresh_decision():
    text = _read_adr()
    assert "DEFAULT_REFRESH_INTERVAL_S = 1.0" in text
    assert "asyncio" in text
    assert "SQLITE_BUSY" in text
    assert "OperationalError" in text
    assert "watchdog" in text
    assert "short-lived" in text


def test_elapsed_time_rule():
    text = _read_adr()
    assert "now_utc - started_at" in text
    assert "ended_at - started_at" in text
    assert "h:mm:ss" in text
    assert "m:ss" in text
    assert "hours are **not** zero-padded" in text


def test_stale_running_rule():
    text = _read_adr()
    assert "STALE_RUNNING_AFTER_S = 120.0" in text
    assert "120.0" in text
    assert "os.kill(pid, 0)" in text
    assert "ProcessLookupError" in text
    assert "PermissionError" in text
    assert "stale (pid unknown)" in text
    assert "find_stale_runs" in text
    assert "threshold_seconds=int(STALE_RUNNING_AFTER_S)" in text
    assert "src/storage/run_store.py" in text
    # No invented column: the timestamp basis is a recorded 0001 column.
    assert "started_at" in text
    assert "updated_at" in text  # named only to record that it does not exist


def test_constraints_no_llm_no_writes():
    text = _read_adr()
    assert "No LLM calls" in text or "no LLM" in text
    assert "strictly read-only observer" in text
    assert "no new third-party dependency" in text.lower()
    assert "INSERT" in text and "UPDATE" in text and "DELETE" in text


def test_cross_reference_to_adr_0001_and_follow_ups():
    text = _read_adr()
    assert "docs/decisions/0001-run-registry-contracts.md" in text
    for task in ("task-009", "task-010", "task-011"):
        assert task in text, f"missing follow-up reference: {task}"
    assert "src/ui/run_board_data.py" in text
    assert "## Follow-ups" in text.splitlines()
    assert "## Consequences" in text.splitlines()
