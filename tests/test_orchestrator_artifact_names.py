"""Plan-scoped artifact name tests (task-021).

Locks down ``docs/decisions/0006-plan-completion-and-plan-scoped-artifact-names.md``:
worktree paths, task branches and circuit-breaker branches include the plan id
so two plans reusing a task label never collide, and a missing plan id never
produces a label-only name.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from orchestrator_agent import (  # noqa: E402
    CIRCUIT_BREAKER_BRANCH_FORMAT,
    TASK_BRANCH_FORMAT,
    WORKTREE_PATH_FORMAT,
    build_orchestrate_prompt,
    circuit_breaker_branch_name,
    describe_task_artifacts,
    task_branch_name,
    task_worktree_path,
)

PLANS = ("agentic", "vote_social")
LABEL = "task-001"


@pytest.mark.parametrize(
    "builder, attribute",
    [
        (task_worktree_path, "worktree"),
        (task_branch_name, "branch"),
        (circuit_breaker_branch_name, "circuit_breaker_branch"),
    ],
)
def test_names_include_the_plan_id_and_are_distinct_across_plans(builder, attribute):
    names = {plan: builder(plan, LABEL) for plan in PLANS}

    assert len(set(names.values())) == len(PLANS)
    for plan, name in names.items():
        assert plan in name, (plan, name)
        assert LABEL in name, (plan, name)

    assert attribute in {"worktree", "branch", "circuit_breaker_branch"}


def test_name_formats_match_adr_0006():
    assert WORKTREE_PATH_FORMAT == "worktrees/{plan_id}/{task_id}"
    assert TASK_BRANCH_FORMAT == "task/{plan_id}/{task_id}"
    assert CIRCUIT_BREAKER_BRANCH_FORMAT == "circuit-breaker/{plan_id}/{task_id}"

    assert task_worktree_path("agentic", "task-001") == "worktrees/agentic/task-001"
    assert task_branch_name("agentic", "task-001") == "task/agentic/task-001"
    assert (
        circuit_breaker_branch_name("agentic", "task-001")
        == "circuit-breaker/agentic/task-001"
    )
    assert task_worktree_path("vote_social", "task-001") == "worktrees/vote_social/task-001"


@pytest.mark.parametrize(
    "builder", [task_worktree_path, task_branch_name, circuit_breaker_branch_name]
)
def test_a_missing_or_invalid_plan_id_is_rejected(builder):
    for bad_plan in ("", "   ", None, "Agentic", "bad/plan", "bad plan"):
        with pytest.raises(ValueError):
            builder(bad_plan, LABEL)
    with pytest.raises(ValueError):
        builder("agentic", "")


def test_slug_labels_conform():
    assert task_branch_name("agentic", "develop-pgvector-schema") == (
        "task/agentic/develop-pgvector-schema"
    )
    assert task_branch_name("agentic", "task-003a") == "task/agentic/task-003a"


def test_describe_task_artifacts_uses_the_helpers_and_needs_plan_id():
    described = describe_task_artifacts(
        {"id": LABEL, "task_id": LABEL, "task_key": 7, "plan_id": "agentic"}
    )
    assert described["worktree"] == task_worktree_path("agentic", LABEL)
    assert described["branch"] == task_branch_name("agentic", LABEL)
    assert described["circuit_breaker_branch"] == circuit_breaker_branch_name(
        "agentic", LABEL
    )

    # No plan_id means no artifact names at all: a label-only name would collide.
    bare = describe_task_artifacts({"id": LABEL, "task_id": LABEL})
    assert "worktree" not in bare and "branch" not in bare
    assert "circuit_breaker_branch" not in bare


def test_orchestrate_prompt_carries_plan_scoped_names_per_plan():
    prompt = build_orchestrate_prompt(
        "agentic",
        "",
        [
            {"id": LABEL, "task_id": LABEL, "task_key": 7, "plan_id": "agentic"},
            {"id": LABEL, "task_id": LABEL, "task_key": 3, "plan_id": "vote_social"},
        ],
        0,
        [],
    )
    assert "worktrees/agentic/task-001" in prompt
    assert "worktrees/vote_social/task-001" in prompt
    assert "task/agentic/task-001" in prompt
    assert "task/vote_social/task-001" in prompt
    assert "circuit-breaker/agentic/task-001" in prompt
    assert "circuit-breaker/vote_social/task-001" in prompt
    assert '"worktrees/task-001"' not in prompt
