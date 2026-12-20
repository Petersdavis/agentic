"""Tests for the active project context environment plumbing (ADR 0003).

Covers the resolution order (explicit argument, then ``AGENTIC_PROJECT_ID``,
then an error), registry validation against the ``projects`` table, the
override flag and echo format, the optional ``project`` argument on
``run_pipeline`` / ``run_agent``, the explicit child-environment snapshot
without mutating ``os.environ``, the Docker forwarded keys, ``plan_id``
pre-binding in ``resolve_role_tools``, and the CLI ``/project`` rule (with and
without a wired registry).
"""

from __future__ import annotations

import json
import os
import sys
import textwrap
from pathlib import Path
from typing import Any, Dict, Iterator, List, Sequence, Tuple

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import tools.cli_tools as cli_tools  # noqa: E402
from cli.cli import Cli  # noqa: E402
from runtime.project_context import (  # noqa: E402
    ENV_PLAN_ID,
    ENV_PROJECT_ID,
    ENV_PROJECT_ROOT,
    ProjectContext,
    ProjectResolutionError,
    build_project_child_env,
    child_project_context,
    export_project_context,
    format_project_context,
    get_env_project_context,
    resolve_project,
)
from runtime.run_context import ENV_PARENT_RUN_ID, ENV_RUN_ID, new_run_id  # noqa: E402
from storage.projects import ProjectRepository  # noqa: E402
from storage.sqlite import bootstrap_store  # noqa: E402
from tools.cli_tools import build_cli_tools  # noqa: E402
from tools.docker_tools import _FORWARDED_ENV_KEYS  # noqa: E402
from tools.role_tools import resolve_role_tools  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_project_env() -> Iterator[None]:
    """Every test starts *and ends* with no project or run context in ``os.environ``.

    ``monkeypatch.delenv`` records nothing for a key that is already absent, so a
    test that writes ``os.environ`` directly — as ``export_project_context`` does
    on the live CLI path — would leak its ``AGENTIC_PROJECT_*`` values into every
    later test in the session. Snapshotting the keys and restoring them in a
    ``finally`` keeps the isolation independent of how the test wrote them.
    """
    keys = (
        ENV_PROJECT_ID,
        ENV_PROJECT_ROOT,
        ENV_PLAN_ID,
        ENV_RUN_ID,
        ENV_PARENT_RUN_ID,
    )
    saved = {key: os.environ.get(key) for key in keys}
    for key in keys:
        os.environ.pop(key, None)
    try:
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _set_project_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    project_id: str = "agentic",
    root: str = "/tmp/agentic",
    plan_id: str = "agentic",
) -> None:
    monkeypatch.setenv(ENV_PROJECT_ID, project_id)
    monkeypatch.setenv(ENV_PROJECT_ROOT, root)
    monkeypatch.setenv(ENV_PLAN_ID, plan_id)


def _python(code: str) -> List[str]:
    return [sys.executable, "-c", textwrap.dedent(code).strip()]


def _registry(*projects: Tuple[str, Path]) -> Tuple[Any, ProjectRepository]:
    store = bootstrap_store(":memory:")
    repository = ProjectRepository(store)
    for name, path in projects:
        repository.register_project(name, path)
    return store, repository


# -- constants and env parsing ------------------------------------------


def test_env_variable_names_are_exact() -> None:
    assert ENV_PROJECT_ID == "AGENTIC_PROJECT_ID"
    assert ENV_PROJECT_ROOT == "AGENTIC_PROJECT_ROOT"
    assert ENV_PLAN_ID == "AGENTIC_PLAN_ID"


def test_get_env_project_context_returns_none_when_unset_or_blank() -> None:
    assert get_env_project_context({}) is None
    assert get_env_project_context({ENV_PROJECT_ID: ""}) is None
    assert get_env_project_context({ENV_PROJECT_ID: "   \t"}) is None
    # A blank project id is unset even when root/plan are populated.
    assert (
        get_env_project_context(
            {ENV_PROJECT_ID: " ", ENV_PROJECT_ROOT: "/r", ENV_PLAN_ID: "p"}
        )
        is None
    )


def test_get_env_project_context_reads_only_the_three_variables() -> None:
    env = {
        ENV_PROJECT_ID: " agentic ",
        ENV_PROJECT_ROOT: "/home/pdavis/dev/agentic",
        ENV_PLAN_ID: "agentic",
        "OTHER_PROJECT": "ignored",
    }
    context = get_env_project_context(env)
    assert context == ProjectContext(
        project_id="agentic",
        root="/home/pdavis/dev/agentic",
        plan_id="agentic",
        overridden=False,
    )
    # Blank root/plan count as unset.
    partial = get_env_project_context(
        {ENV_PROJECT_ID: "agentic", ENV_PROJECT_ROOT: "  ", ENV_PLAN_ID: ""}
    )
    assert partial == ProjectContext(
        project_id="agentic", root=None, plan_id=None, overridden=False
    )


# -- resolution order ----------------------------------------------------


def test_resolution_order_argument_wins_and_flags_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_project_env(monkeypatch, project_id="agentic")
    context = resolve_project("vote_social")
    assert context.project_id == "vote_social"
    assert context.overridden is True
    # Without a registry the overridden project's root/plan stay unknown.
    assert context.root is None
    assert context.plan_id is None


def test_resolution_argument_matching_env_is_not_an_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_project_env(monkeypatch, project_id="agentic")
    context = resolve_project("agentic")
    assert context.overridden is False
    # Same project as the environment: environment root/plan are reused.
    assert context.root == "/tmp/agentic"
    assert context.plan_id == "agentic"


def test_resolution_falls_back_to_environment_when_argument_is_blank(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_project_env(monkeypatch, project_id="agentic")
    for argument in (None, "", "   "):
        context = resolve_project(argument)
        assert context == ProjectContext(
            project_id="agentic",
            root="/tmp/agentic",
            plan_id="agentic",
            overridden=False,
        )


def test_resolution_errors_when_neither_argument_nor_env_supplies_project() -> None:
    with pytest.raises(ProjectResolutionError) as excinfo:
        resolve_project(None)
    message = str(excinfo.value)
    assert ENV_PROJECT_ID in message
    assert ENV_PROJECT_ROOT in message
    assert ENV_PLAN_ID in message


def test_resolution_never_falls_back_to_a_default_project() -> None:
    # A registry full of projects must not be used as a default source.
    _store, repository = _registry(("agentic", Path("/tmp/agentic")))
    with pytest.raises(ProjectResolutionError):
        resolve_project(None, store=repository)
    with pytest.raises(ProjectResolutionError):
        resolve_project("   ", store=repository)


# -- registry validation -------------------------------------------------


def test_unknown_project_error_lists_valid_ids_without_side_effects(
    tmp_path: Path,
) -> None:
    store, repository = _registry(
        ("agentic", tmp_path / "agentic"),
        ("vote_social", tmp_path / "vote_social"),
    )
    before = {row["id"] for row in repository.list_projects()}

    with pytest.raises(ProjectResolutionError) as excinfo:
        resolve_project("does_not_exist", store=repository)

    message = str(excinfo.value)
    assert "does_not_exist" in message
    assert "agentic" in message
    assert "vote_social" in message
    # No project was registered as a side effect.
    assert {row["id"] for row in repository.list_projects()} == before

    # The raw SqliteStore-like is accepted and wrapped lazily too.
    with pytest.raises(ProjectResolutionError) as store_exc:
        resolve_project("does_not_exist", store=store)
    assert "agentic" in str(store_exc.value)


def test_known_project_takes_root_and_plan_id_from_the_registry(
    tmp_path: Path,
) -> None:
    root = tmp_path / "agentic"
    root.mkdir()
    _store, repository = _registry(("agentic", root))

    context = resolve_project("agentic", store=repository)

    assert context.project_id == "agentic"
    assert context.root == str(root.resolve())
    assert context.plan_id == "agentic"
    assert context.overridden is False


def test_unknown_environment_project_fails_fast_with_a_store(tmp_path: Path) -> None:
    _store, repository = _registry(("agentic", tmp_path / "agentic"))
    env = {ENV_PROJECT_ID: "ghost_project"}
    with pytest.raises(ProjectResolutionError) as excinfo:
        resolve_project(None, store=repository, env=env)
    assert "agentic" in str(excinfo.value)


# -- echo formatting -----------------------------------------------------


def test_format_project_context_renders_unknown_values_as_dash() -> None:
    context = ProjectContext(project_id="agentic", root=None, plan_id=None)
    assert (
        format_project_context(context)
        == "project=agentic root=- plan_id=-"
    )


def test_format_project_context_appends_override_with_env_project() -> None:
    context = ProjectContext(
        project_id="vote_social",
        root="/tmp/vote_social",
        plan_id="vote_social",
        overridden=True,
    )
    assert format_project_context(context, env_project_id="agentic") == (
        "project=vote_social root=/tmp/vote_social plan_id=vote_social "
        "override=explicit env_project=agentic"
    )


# -- export + child env snapshot ----------------------------------------


def test_export_project_context_sets_and_clears_variables() -> None:
    env: Dict[str, str] = {
        "UNRELATED": "keep",
        ENV_PROJECT_ROOT: "/stale/root",
        ENV_PLAN_ID: "stale_plan",
    }
    export_project_context(
        ProjectContext(project_id="agentic", root="/repo", plan_id="plan_a"),
        env=env,
    )
    assert env == {
        "UNRELATED": "keep",
        ENV_PROJECT_ID: "agentic",
        ENV_PROJECT_ROOT: "/repo",
        ENV_PLAN_ID: "plan_a",
    }

    # Unknown root/plan are removed rather than left stale.
    export_project_context(ProjectContext(project_id="other", root=None, plan_id=None), env=env)
    assert env == {"UNRELATED": "keep", ENV_PROJECT_ID: "other"}

    export_project_context(None, env=env)
    assert env == {"UNRELATED": "keep"}


def test_build_project_child_env_sets_and_pops_without_mutating_base() -> None:
    base = {
        "KEEP": "me",
        ENV_PROJECT_ID: "stale",
        ENV_PROJECT_ROOT: "/stale/root",
        ENV_PLAN_ID: "stale_plan",
    }
    original = dict(base)
    child = build_project_child_env(
        ProjectContext(project_id="agentic", root="/repo", plan_id="p1"),
        base_env=base,
    )
    assert child == {
        "KEEP": "me",
        ENV_PROJECT_ID: "agentic",
        ENV_PROJECT_ROOT: "/repo",
        ENV_PLAN_ID: "p1",
    }
    assert base == original

    # Unknown root/plan pop the inherited values so nothing stale leaks.
    popped = build_project_child_env(
        ProjectContext(project_id="other", root=None, plan_id=None),
        base_env=base,
    )
    assert popped == {"KEEP": "me", ENV_PROJECT_ID: "other"}

    # A None context leaves the snapshot untouched.
    untouched = build_project_child_env(None, base_env=base)
    assert untouched == original


def test_build_project_child_env_composes_with_run_context_builder() -> None:
    parent = new_run_id()
    child_run = new_run_id()
    child = build_project_child_env(
        ProjectContext(project_id="agentic", root="/repo", plan_id="p1"),
        base_env={ENV_RUN_ID: parent},
        run_id=child_run,
    )
    assert child[ENV_RUN_ID] == child_run
    assert child[ENV_PARENT_RUN_ID] == parent
    assert child[ENV_PROJECT_ID] == "agentic"


# -- run_pipeline / run_agent tools --------------------------------------


def _tool_fixture(
    tmp_path: Path, runner: Any, **kwargs: Any
) -> Dict[str, Any]:
    (tmp_path / "src" / "pipelines").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "pipelines" / "task_groomer.py").write_text(
        "", encoding="utf-8"
    )
    (tmp_path / "src" / "roles").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "roles" / "task_manager.agents.md").write_text(
        "", encoding="utf-8"
    )
    (tmp_path / "src" / "exec_agent.py").write_text("", encoding="utf-8")
    tools = build_cli_tools(
        root=tmp_path,
        pipelines=("task_groomer",),
        roles=("task_manager",),
        runner=runner,
        **kwargs,
    )
    return {item.name: item for item in tools}


class _Runner:
    def __init__(self, output: str = "exit_code: 0") -> None:
        self.output = output
        self.calls: List[Tuple[List[str], str, Path, float]] = []

    def __call__(
        self, command: Sequence[str], stdin_text: str, cwd: Path, timeout: float
    ) -> str:
        self.calls.append((list(command), stdin_text, cwd, timeout))
        return self.output


def test_run_pipeline_defaults_to_environment_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_project_env(
        monkeypatch, project_id="agentic", root="/tmp/agentic", plan_id="agentic"
    )
    runner = _Runner()
    tools = _tool_fixture(tmp_path, runner)

    result = tools["run_pipeline"].invoke(
        {"pipeline": "task_groomer", "prompt": "groom it"}
    )

    assert runner.calls[0][0][-2:] == ["--project", "agentic"]
    echo, remainder = result.split("\n", 1)
    assert echo == "project=agentic root=/tmp/agentic plan_id=agentic"
    assert remainder == "exit_code: 0"


def test_run_pipeline_explicit_override_echoes_both_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_project_env(monkeypatch, project_id="agentic")
    runner = _Runner()
    tools = _tool_fixture(tmp_path, runner)

    result = tools["run_pipeline"].invoke(
        {"pipeline": "task_groomer", "project": "vote_social", "prompt": "go"}
    )

    assert runner.calls[0][0][-2:] == ["--project", "vote_social"]
    first_line = result.splitlines()[0]
    assert first_line.startswith("project=vote_social ")
    assert "override=explicit env_project=agentic" in first_line


def test_run_pipeline_lone_explicit_argument_is_not_echoed(tmp_path: Path) -> None:
    runner = _Runner()
    tools = _tool_fixture(tmp_path, runner)

    result = tools["run_pipeline"].invoke(
        {"pipeline": "task_groomer", "project": "demo", "prompt": "go"}
    )

    assert result == "exit_code: 0"
    assert runner.calls[0][0][-2:] == ["--project", "demo"]


def test_run_pipeline_errors_without_argument_or_environment(tmp_path: Path) -> None:
    runner = _Runner()
    tools = _tool_fixture(tmp_path, runner)

    result = tools["run_pipeline"].invoke(
        {"pipeline": "task_groomer", "prompt": "go"}
    )

    assert runner.calls == []
    assert ENV_PROJECT_ID in result
    assert ENV_PROJECT_ROOT in result
    assert ENV_PLAN_ID in result


def test_run_pipeline_truncates_output_only_not_the_echo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_project_env(monkeypatch, project_id="agentic")
    runner = _Runner(output="x" * 200)
    tools = _tool_fixture(tmp_path, runner, max_output_chars=20)

    result = tools["run_pipeline"].invoke(
        {"pipeline": "task_groomer", "prompt": "go"}
    )

    echo, remainder = result.split("\n", 1)
    assert echo == "project=agentic root=/tmp/agentic plan_id=agentic"
    assert "[180 character(s) omitted]" in remainder
    assert len(remainder) < 100


def test_run_agent_defaults_to_environment_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_project_env(monkeypatch, project_id="agentic")
    runner = _Runner()
    tools = _tool_fixture(tmp_path, runner)

    result = tools["run_agent"].invoke(
        {"role": "task_manager", "prompt": "list plans"}
    )

    assert runner.calls[0][0][1].endswith("exec_agent.py")
    echo, remainder = result.split("\n", 1)
    assert echo == "project=agentic root=/tmp/agentic plan_id=agentic"
    assert remainder == "exit_code: 0"


def test_run_agent_without_project_or_env_spawns_without_echo(tmp_path: Path) -> None:
    runner = _Runner()
    tools = _tool_fixture(tmp_path, runner)

    result = tools["run_agent"].invoke(
        {"role": "task_manager", "prompt": "list plans"}
    )

    assert result == "exit_code: 0"
    assert len(runner.calls) == 1


def test_run_agent_explicit_override_echoes_both_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_project_env(monkeypatch, project_id="agentic")
    runner = _Runner()
    tools = _tool_fixture(tmp_path, runner)

    result = tools["run_agent"].invoke(
        {"role": "task_manager", "prompt": "x", "project": "vote_social"}
    )

    first_line = result.splitlines()[0]
    assert first_line.startswith("project=vote_social ")
    assert "override=explicit env_project=agentic" in first_line


# -- _run_command child environment snapshot -----------------------------


def _child_env_probe(tmp_path: Path) -> List[str]:
    return _python(
        """
        import json, os
        print(json.dumps({
            "project_id": os.environ.get("AGENTIC_PROJECT_ID"),
            "project_root": os.environ.get("AGENTIC_PROJECT_ROOT"),
            "plan_id": os.environ.get("AGENTIC_PLAN_ID"),
            "run_id": os.environ.get("AGENTIC_RUN_ID"),
            "parent_run_id": os.environ.get("AGENTIC_PARENT_RUN_ID"),
        }))
        """
    )


def _probe_output(result: str) -> Dict[str, Any]:
    assert result.startswith("exit_code: 0\nstdout:\n"), result
    return json.loads(result.split("stdout:\n", 1)[1])


def test_run_command_passes_scoped_project_snapshot_without_mutating_os_environ(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENV_PROJECT_ID, "ambient")
    context = ProjectContext(
        project_id="agentic", root="/tmp/agentic", plan_id="plan_a"
    )

    with child_project_context(context):
        result = cli_tools._run_command(
            _child_env_probe(tmp_path), "", tmp_path, 30.0
        )

    seen = _probe_output(result)
    assert seen["project_id"] == "agentic"
    assert seen["project_root"] == "/tmp/agentic"
    assert seen["plan_id"] == "plan_a"
    # os.environ is never mutated by the tool call.
    assert os.environ[ENV_PROJECT_ID] == "ambient"
    assert ENV_PROJECT_ROOT not in os.environ
    assert ENV_PLAN_ID not in os.environ


def test_run_command_pops_stale_inherited_project_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENV_PROJECT_ID, "stale")
    monkeypatch.setenv(ENV_PROJECT_ROOT, "/stale/root")
    monkeypatch.setenv(ENV_PLAN_ID, "stale_plan")

    with child_project_context(
        ProjectContext(project_id="agentic", root=None, plan_id=None)
    ):
        result = cli_tools._run_command(
            _child_env_probe(tmp_path), "", tmp_path, 30.0
        )

    seen = _probe_output(result)
    assert seen["project_id"] == "agentic"
    assert seen["project_root"] is None
    assert seen["plan_id"] is None
    # Inherited ambient values survive in the parent process untouched.
    assert os.environ[ENV_PROJECT_ID] == "stale"
    assert os.environ[ENV_PROJECT_ROOT] == "/stale/root"


def test_run_command_falls_back_to_ambient_project_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_project_env(
        monkeypatch, project_id="agentic", root="/tmp/agentic", plan_id="agentic"
    )

    result = cli_tools._run_command(
        _child_env_probe(tmp_path), "", tmp_path, 30.0
    )

    seen = _probe_output(result)
    assert seen["project_id"] == "agentic"
    assert seen["project_root"] == "/tmp/agentic"
    assert seen["plan_id"] == "agentic"


def test_run_command_keeps_inherited_run_ids_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = new_run_id()
    parent_run_id = new_run_id()
    monkeypatch.setenv(ENV_RUN_ID, run_id)
    monkeypatch.setenv(ENV_PARENT_RUN_ID, parent_run_id)
    # No registry work: the run store seam is never needed for this probe.
    monkeypatch.setattr(cli_tools, "_resolve_run_store", lambda: None)

    result = cli_tools._run_command(
        _child_env_probe(tmp_path), "", tmp_path, 30.0
    )

    seen = _probe_output(result)
    assert seen["run_id"] == run_id
    assert seen["parent_run_id"] == parent_run_id


# -- docker forwarded keys -----------------------------------------------


def test_docker_forwarded_env_keys_include_project_context() -> None:
    for key in (ENV_PROJECT_ID, ENV_PROJECT_ROOT, ENV_PLAN_ID):
        assert key in _FORWARDED_ENV_KEYS


# -- role tool plan_id pre-binding ---------------------------------------


def test_resolve_role_tools_binds_plan_id_from_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _repository = _registry(
        ("agentic", tmp_path / "agentic"),
        ("vote_social", tmp_path / "vote_social"),
    )
    _set_project_env(
        monkeypatch, project_id="agentic", root=str(tmp_path), plan_id="agentic"
    )

    tools = {item.name: item for item in resolve_role_tools("task_manager", store=store)}

    bound = json.loads(tools["get_plan"].invoke({}))
    assert bound["ok"] is True
    assert bound["results"]["plan"]["id"] == "agentic"

    # An explicit plan_id still wins for cross-plan calls.
    cross = json.loads(tools["get_plan"].invoke({"plan_id": "vote_social"}))
    assert cross["ok"] is True
    assert cross["results"]["plan"]["id"] == "vote_social"

    # Every plan-scoped tool accepts the implicit bound plan.
    assert json.loads(tools["pending_tasks"].invoke({}))["ok"] is True
    assert json.loads(tools["validate_plan"].invoke({}))["ok"] is True
    assert json.loads(tools["upsert_tasks"].invoke({"tasks": []}))["ok"] is True


def test_resolve_role_tools_binds_explicit_plan_id_argument(tmp_path: Path) -> None:
    store, _repository = _registry(
        ("agentic", tmp_path / "agentic"),
        ("vote_social", tmp_path / "vote_social"),
    )

    tools = {
        item.name: item
        for item in resolve_role_tools(
            "task_manager", store=store, plan_id="vote_social"
        )
    }

    result = json.loads(tools["get_plan"].invoke({}))
    assert result["ok"] is True
    assert result["results"]["plan"]["id"] == "vote_social"


def test_resolve_role_tools_unbound_plan_delegates_the_error(tmp_path: Path) -> None:
    store, _repository = _registry(("agentic", tmp_path / "agentic"))

    tools = {item.name: item for item in resolve_role_tools("task_manager", store=store)}

    result = json.loads(tools["get_plan"].invoke({}))
    assert result["ok"] is False
    assert "plan_id" in json.dumps(result)


# -- CLI /project rule ---------------------------------------------------


def test_cli_project_with_registry_validates_and_exports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "agentic"
    root.mkdir()
    _store, repository = _registry(("agentic", root))
    outputs: List[str] = []
    cli = Cli(output=outputs.append, project_repository=repository)

    result = cli.handle_input("/project agentic")

    assert result.output == "active project: agentic"
    assert cli.active_project == "agentic"
    assert os.environ[ENV_PROJECT_ID] == "agentic"
    assert os.environ[ENV_PROJECT_ROOT] == str(root.resolve())
    assert os.environ[ENV_PLAN_ID] == "agentic"


def test_cli_project_with_registry_rejects_unknown_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _store, repository = _registry(
        ("agentic", tmp_path / "agentic"),
        ("vote_social", tmp_path / "vote_social"),
    )
    cli = Cli(output=lambda _: None, project_repository=repository)

    result = cli.handle_input("/project nope")

    assert "unknown project 'nope'" in result.output
    assert "agentic" in result.output
    assert "vote_social" in result.output
    assert cli.active_project is None
    assert ENV_PROJECT_ID not in os.environ
    assert ENV_PROJECT_ROOT not in os.environ
    assert ENV_PLAN_ID not in os.environ


def test_cli_project_without_registry_keeps_legacy_behaviour() -> None:
    cli = Cli(output=lambda _: None)

    result = cli.handle_input("/project demo")

    assert result.output == "active project: demo"
    assert cli.active_project == "demo"
    assert ENV_PROJECT_ID not in os.environ


def test_cli_project_without_selector_reports_current() -> None:
    cli = Cli(output=lambda _: None)
    assert cli.handle_input("/project").output == "active project: <none>"
    cli.handle_input("/project demo")
    assert cli.handle_input("/project").output == "active project: demo"


class _FakeAgent:
    def chat(self, prompt: str) -> str:  # pragma: no cover - not used here
        return "ok"


def test_build_cli_wires_optional_project_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, telemetry: Any
) -> None:
    from cli.orchestrator_runner import OrchestratorRunResult
    from main import build_cli

    root = tmp_path / "agentic"
    root.mkdir()
    store, _repository = _registry(("agentic", root))

    cli = build_cli(
        _FakeAgent(),
        output=lambda _: None,
        telemetry=telemetry,
        run_orchestrator=lambda project, prompt: OrchestratorRunResult(
            output="", returncode=0
        ),
        project_store=store,
    )

    assert cli.handle_input("/project agentic").output == "active project: agentic"
    assert os.environ[ENV_PROJECT_ID] == "agentic"
    error = cli.handle_input("/project missing")
    assert "unknown project" in error.output
    # Untouched by the rejected switch.
    assert os.environ[ENV_PROJECT_ID] == "agentic"
    assert cli.active_project == "agentic"
