"""Contract check for ADR 0010 (multi-panel console delivery technology).

This test imports no runtime modules, opens no database and writes no files: it
reads ``docs/decisions/0010-multi-panel-console-delivery-technology.md`` together
with ``pyproject.toml`` and ``pdm.lock`` as text, and asserts that the delivery
technology decision is committed, comparable and consistent with the declared
dependency set.

Covered here: the five machine-read ``Decision summary`` fields exist and each
names exactly one value; exactly one delivery technology is selected (no hybrid,
conditional or deferred wording); the comparison covers every required criterion;
the rejected alternative, host/display requirements, packaging impact and the
consequences for the console tasks 008-013 are recorded; the named new runtime
dependency is either ``none`` (in which case the selected package must already
be declared and locked) or a package that really is declared in
``[project].dependencies`` and present in ``pdm.lock`` under a consistent
constraint.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ADR_PATH = ROOT / "docs" / "decisions" / "0010-multi-panel-console-delivery-technology.md"
PYPROJECT_PATH = ROOT / "pyproject.toml"
LOCK_PATH = ROOT / "pdm.lock"

SUMMARY_HEADING = "## Decision summary"

SUMMARY_FIELDS = (
    "Selected technology",
    "Primary import module",
    "New runtime dependency",
    "Display requirement",
    "Packaging impact",
)

# Wording that would turn the decision into a hybrid, conditional or deferred one.
HEDGES = (
    " or ",
    "either",
    "hybrid",
    "conditional",
    "deferred",
    "undecided",
    "tbd",
    "to be decided",
    "pending",
)

COMPARISON_CRITERIA = (
    "keyboard-driven three-panel navigation",
    "async refresh integration",
    "rendering latency",
    "headless",
    "ssh",
    "display server",
    "cross-platform",
    "testability",
    "packaging",
    "maintenance risk",
)

DOWNSTREAM_TASKS = (
    "task-008",
    "task-009",
    "task-010",
    "task-011",
    "task-012",
    "task-013",
)


def _read_adr() -> str:
    assert ADR_PATH.is_file(), f"missing decision record: {ADR_PATH}"
    return ADR_PATH.read_text(encoding="utf-8")


def _summary_section(text: str) -> list[str]:
    """Return the lines of the ``## Decision summary`` section, heading excluded."""
    lines = text.splitlines()
    assert SUMMARY_HEADING in lines, f"missing section heading: {SUMMARY_HEADING!r}"
    start = lines.index(SUMMARY_HEADING)
    rest = lines[start + 1 :]
    end = next(
        (index for index, line in enumerate(rest) if line.startswith("## ")),
        len(rest),
    )
    return rest[:end]


def _summary_field_lines(text: str) -> dict[str, str]:
    """Map each labelled Decision summary field to its value.

    Each field must occupy its own line, starting at column 0 with the exact
    label, so downstream tasks can read the values with a plain label match.
    """
    section = _summary_section(text)
    found: dict[str, list[str]] = {label: [] for label in SUMMARY_FIELDS}
    for line in section:
        for label in SUMMARY_FIELDS:
            prefix = f"{label}:"
            if line.startswith(prefix):
                found[label].append(line[len(prefix) :].strip())
    values: dict[str, str] = {}
    for label in SUMMARY_FIELDS:
        occurrences = found[label]
        assert occurrences, f"Decision summary is missing the field {label!r}"
        assert len(occurrences) == 1, (
            f"Decision summary field {label!r} appears {len(occurrences)} times; "
            "it must appear exactly once"
        )
        values[label] = occurrences[0]
    return values


def _normalize(name: str) -> str:
    return name.strip().lower().replace("_", "-")


def _requirement_name(requirement: str) -> str:
    """Return the distribution name of a PEP 508 requirement string."""
    match = re.match(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)", requirement)
    assert match is not None, f"unparsable requirement: {requirement!r}"
    return _normalize(match.group(1))


def _version_tuple(version: str) -> tuple[int, ...]:
    parts = re.findall(r"\d+", version)
    assert parts, f"unparsable version: {version!r}"
    return tuple(int(part) for part in parts)


def _declared_dependencies() -> list[str]:
    data = tomllib.loads(PYPROJECT_PATH.read_text(encoding="utf-8"))
    return list(data["project"]["dependencies"])


def _locked_versions() -> dict[str, str]:
    data = tomllib.loads(LOCK_PATH.read_text(encoding="utf-8"))
    return {_normalize(package["name"]): package["version"] for package in data["package"]}


def test_adr_exists_and_uses_the_house_heading_style():
    text = _read_adr()
    assert text.startswith("# 0010 \u2014 "), "H1 must be '# 0010 \u2014 <title>'"
    for bullet in ("- **Status:**", "- **Date:**", "- **Scope:**", "- **Related:**"):
        assert bullet in text, f"missing metadata bullet: {bullet}"
    for heading in ("## Context", "## Decision", "## Consequences"):
        assert heading in text.splitlines(), f"missing heading: {heading!r}"


def test_decision_summary_has_the_five_labelled_fields_once_each():
    values = _summary_field_lines(_read_adr())
    for label in SUMMARY_FIELDS:
        assert values[label], f"Decision summary field {label!r} has an empty value"


def test_exactly_one_technology_is_selected():
    selected = _summary_field_lines(_read_adr())["Selected technology"]
    assert selected, "Selected technology must not be empty"
    lowered = selected.lower()
    for hedge in HEDGES:
        assert hedge not in lowered, (
            f"Selected technology must commit to one option; found {hedge!r} in "
            f"{selected!r}"
        )
    assert "prompt_toolkit" in selected, (
        "the selected delivery technology must name the chosen toolkit"
    )


def test_primary_import_module_matches_the_selected_technology():
    values = _summary_field_lines(_read_adr())
    module = values["Primary import module"]
    assert re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", module), (
        f"Primary import module must be a single importable module name, got {module!r}"
    )
    assert module == "prompt_toolkit"
    assert module in values["Selected technology"]


def test_display_requirement_is_terminal_only():
    display = _summary_field_lines(_read_adr())["Display requirement"].lower()
    assert "terminal" in display, "the display requirement must name the terminal"
    for forbidden in ("x11", "wayland", "display server", "gui"):
        assert forbidden not in display, (
            f"Display requirement {display!r} must not require a display server"
        )


def test_packaging_impact_is_recorded_in_the_summary_and_in_prose():
    impact = _summary_field_lines(_read_adr())["Packaging impact"]
    assert impact, "Packaging impact must not be empty"
    assert "prompt-toolkit>=3.0.53" in impact
    text = _read_adr()
    assert "## 4. Packaging impact" in text.splitlines()
    assert "prompt-toolkit>=3.0.53" in text


def test_new_runtime_dependency_is_consistent_with_pyproject_and_lock():
    dependency = _summary_field_lines(_read_adr())["New runtime dependency"].strip()
    declared = _declared_dependencies()
    declared_names = {_requirement_name(requirement) for requirement in declared}
    locked = _locked_versions()

    if dependency.lower() == "none":
        # "none" is only truthful when the selected package is already declared
        # and already locked; then this task changes neither file.
        assert "prompt-toolkit" in declared_names, (
            "the ADR claims no new runtime dependency, but prompt-toolkit is not "
            "declared in [project].dependencies"
        )
        assert "prompt-toolkit" in locked, (
            "the ADR claims no new runtime dependency, but prompt-toolkit is not "
            "present in pdm.lock"
        )
        return

    name = _requirement_name(dependency)
    assert name in declared_names, (
        f"the ADR names {name!r} as a new runtime dependency, but it is not "
        "declared in [project].dependencies"
    )
    assert name in locked, (
        f"the ADR names {name!r} as a new runtime dependency, but it is not "
        "present in pdm.lock"
    )
    match = re.search(r">=\s*([0-9][0-9A-Za-z.]*)", dependency)
    if match is not None:
        floor = _version_tuple(match.group(1))
        assert _version_tuple(locked[name])[: len(floor)] >= floor, (
            f"pdm.lock pins {name} {locked[name]}, which does not satisfy the ADR "
            f"constraint {dependency!r}"
        )


def test_the_declared_constraint_covers_the_installed_prompt_toolkit_apis():
    data = tomllib.loads(PYPROJECT_PATH.read_text(encoding="utf-8"))
    requirement = next(
        item
        for item in data["project"]["dependencies"]
        if _requirement_name(item) == "prompt-toolkit"
    )
    assert requirement == "prompt-toolkit>=3.0.53", (
        "the recorded constraint is prompt-toolkit>=3.0.53; changing it is out of "
        f"scope for this decision (found {requirement!r})"
    )
    locked = _locked_versions()["prompt-toolkit"]
    assert _version_tuple(locked)[:3] >= (3, 0, 53), (
        f"the locked prompt-toolkit {locked} does not satisfy {requirement}"
    )


def test_the_alternative_is_rejected_with_reasons():
    text = _read_adr()
    lowered = text.lower()
    assert "desktop gui toolkit" in lowered, "the rejected alternative must be named"
    assert "rejected" in lowered
    assert "## 5. The rejected alternative: a desktop GUI toolkit" in text.splitlines()
    for reason in ("display server", "xvfb", "ssh", "second ui stack", "licence", "latency"):
        assert reason in lowered, f"missing rejection reason: {reason!r}"
    assert "prompt_toolkit" in text


def test_comparison_covers_every_required_criterion():
    adr = _read_adr()
    assert "## 2. Comparison" in adr.splitlines()
    lowered = adr.lower()
    for criterion in COMPARISON_CRITERIA:
        assert criterion in lowered, f"comparison is missing the criterion: {criterion!r}"


def test_host_and_display_requirements_and_packaging_impact_are_documented():
    text = _read_adr()
    for heading in (
        "## 3. Host and display requirements",
        "## 4. Packaging impact",
        "## 6. Consequences for tasks 008\u2013013",
    ):
        assert heading in text.splitlines(), f"missing section: {heading!r}"
    assert "terminal only" in text.lower()
    assert "[project.scripts]" in text
    assert "pdm.lock" in text
    assert "pyproject.toml" in text


def test_consequences_cover_the_console_tasks_008_to_013():
    text = _read_adr()
    for task in DOWNSTREAM_TASKS:
        assert task in text, f"missing consequence for downstream {task}"
    for unit in ("three-panel shell", "panels", "refresh loop", "entrypoint"):
        assert unit in text, f"missing downstream unit of work: {unit!r}"
    assert "pre_run" in text
    assert "invalidate" in text


def test_cross_references_name_existing_decision_records_only():
    text = _read_adr()
    referenced = set(re.findall(r"docs/decisions/([0-9]{4}-[0-9a-z-]+\.md)", text))
    assert referenced, "the ADR must cross-reference the sibling decision records"
    for name in referenced:
        path = ROOT / "docs" / "decisions" / name
        assert path.is_file(), f"dangling decision-record reference: {name}"


def test_the_decision_record_is_the_only_artifact_of_this_task():
    text = _read_adr()
    assert "Out of scope for this task:" in text
    assert "nothing under" in text and "`src/`" in text
    # The record must not claim to create implementation code for the console.
    for marker in ("src/ui/console", "src/ui/panels"):
        assert marker not in text, (
            f"the decision record must not name a console module it creates: {marker!r}"
        )
