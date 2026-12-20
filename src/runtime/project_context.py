"""Active project context via process environment variables (ADR 0003).

Implements ``docs/decisions/0003-project-context-env.md``: the active project is
tracked in Python as the ``AGENTIC_PROJECT_ID`` / ``AGENTIC_PROJECT_ROOT`` /
``AGENTIC_PLAN_ID`` process environment variables and read by the tool context
before any child process is invoked.

Resolution order for any tool that needs a project:

1. an explicit, non-blank argument;
2. otherwise ``AGENTIC_PROJECT_ID`` from the process environment;
3. otherwise an error (:class:`ProjectResolutionError`) — no default, no
   guessing, no silent fallback.

An explicit argument that differs from ``AGENTIC_PROJECT_ID`` is a deliberate
override: it is allowed, flagged with ``overridden=True``, and both the requested
and the environment value are echoed. A blank or whitespace-only value counts as
unset for every one of the three variables.

This module is deliberately pure stdlib at import time (``contextlib``,
``contextvars``, ``dataclasses``, ``os``, ``typing``): a child process must be
able to read its project context without importing the storage layer. The
storage import needed to validate against the SQLite ``projects`` registry and
the ``runtime.run_context`` import needed to compose run ids are both lazy,
inside the functions that use them.

Writing rule (orchestrator ruling R1): :func:`export_project_context` is the
ONLY writer of the three ``AGENTIC_PROJECT_*`` variables in the whole codebase,
and it is called by the session owner (``Cli`` on ``/project``) to publish the
active project into the CLI process environment. The tool call path
(``src/tools/cli_tools.py``, ``src/tools/docker_tools.py``) is read-only with
respect to ``os.environ``: it builds an explicit child-environment snapshot
(:func:`build_project_child_env`) and passes that to ``subprocess.Popen``. That
is required because ``docker_tools._ambient_project_id()`` /
``_FORWARDED_ENV_KEYS``, the ``plan_id`` pre-binding at role-tool construction
time and ``orchestrator_runner._prepare_child_run()`` all read the environment
of the process that owns the session.
"""

from __future__ import annotations

import contextlib
import contextvars
import os
from dataclasses import dataclass
from typing import Any, Iterator, Mapping, MutableMapping

#: Environment variable carrying the canonical project id (``projects.id``).
ENV_PROJECT_ID = "AGENTIC_PROJECT_ID"

#: Environment variable carrying the absolute repository root (``projects.path``).
ENV_PROJECT_ROOT = "AGENTIC_PROJECT_ROOT"

#: Environment variable carrying the plan id (``projects.plan_id``).
ENV_PLAN_ID = "AGENTIC_PLAN_ID"

#: All three project-context variables, in publication order.
PROJECT_ENV_KEYS = (ENV_PROJECT_ID, ENV_PROJECT_ROOT, ENV_PLAN_ID)


class ProjectResolutionError(RuntimeError):
    """Raised when no project can be resolved, or the resolved id is unknown.

    The message always names the ``AGENTIC_PROJECT_*`` variables and — whenever
    the ``projects`` registry is available — lists the valid project ids. An
    unknown id fails fast; it is never registered as a side effect.
    """


@dataclass(frozen=True)
class ProjectContext:
    """Resolved active project context.

    Attributes:
        project_id: Canonical project id (a ``projects.id`` slug).
        root: Absolute repository root, or ``None`` when unknown.
        plan_id: Plan id, or ``None`` when unknown.
        overridden: ``True`` when an explicit argument won over a different
            ``AGENTIC_PROJECT_ID`` value from the environment.
    """

    project_id: str
    root: str | None
    plan_id: str | None
    overridden: bool = False


def _clean(value: Any) -> str | None:
    """Return ``value`` stripped, or ``None`` when unset/blank."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def get_env_project_context(
    env: Mapping[str, str] | None = None,
) -> ProjectContext | None:
    """Read the active project context from the three ``AGENTIC_PROJECT_*`` vars.

    ``env`` defaults to ``os.environ`` and is never mutated. Only
    ``AGENTIC_PROJECT_ID``, ``AGENTIC_PROJECT_ROOT`` and ``AGENTIC_PLAN_ID`` are
    consulted; empty or whitespace-only values count as unset. Because the
    project id is the presence check, a blank ``AGENTIC_PROJECT_ID`` means there
    is no environment context (even if the root or plan id happen to be set).
    """
    source = os.environ if env is None else env
    project_id = _clean(source.get(ENV_PROJECT_ID))
    if project_id is None:
        return None
    return ProjectContext(
        project_id=project_id,
        root=_clean(source.get(ENV_PROJECT_ROOT)),
        plan_id=_clean(source.get(ENV_PLAN_ID)),
    )


def _project_repository(store: Any) -> Any:
    """Return a project-registry repository for ``store``.

    Accepts either an existing ``ProjectRepository`` (duck-typed on
    ``get_project``/``list_projects``) or a ``SqliteStore``-like, which is
    wrapped lazily so importing this module never imports the storage layer.
    """
    from storage.projects import ProjectRepository

    if isinstance(store, ProjectRepository):
        return store
    if hasattr(store, "get_project") and hasattr(store, "list_projects"):
        return store
    return ProjectRepository(store)


def _valid_project_ids(repository: Any) -> list[str]:
    """Return the sorted valid project ids from the registry."""
    rows = repository.list_projects()
    return sorted(str(row["id"]) for row in rows if row.get("id"))


def _valid_ids_suffix(valid_ids: list[str]) -> str:
    if valid_ids:
        return f"valid project ids: {', '.join(valid_ids)}"
    return "no projects are registered"


def _unknown_project_error(project_id: str, valid_ids: list[str]) -> ProjectResolutionError:
    return ProjectResolutionError(
        f"unknown project '{project_id}'; set {ENV_PROJECT_ID} to one of the "
        f"registered projects ({_valid_ids_suffix(valid_ids)})"
    )


def _missing_project_error(valid_ids: list[str]) -> ProjectResolutionError:
    message = (
        "no active project resolved: pass an explicit project id or set "
        f"{ENV_PROJECT_ID} (with {ENV_PROJECT_ROOT} and {ENV_PLAN_ID})"
    )
    if valid_ids:
        message += f"; {_valid_ids_suffix(valid_ids)}"
    return ProjectResolutionError(message)


def resolve_project(
    argument: str | None,
    *,
    store: Any = None,
    env: Mapping[str, str] | None = None,
) -> ProjectContext:
    """Resolve the active project, following ADR 0003's resolution order.

    1. An explicit non-blank ``argument`` wins. When it differs from the
       environment's ``AGENTIC_PROJECT_ID`` it is flagged
       (``overridden=True``) rather than ignored. With ``store`` given the id is
       looked up in the SQLite ``projects`` registry (via
       :class:`storage.projects.ProjectRepository`) and an unknown id raises
       :class:`ProjectResolutionError` listing the valid project ids; nothing is
       registered as a side effect. A found row supplies ``root``
       (``projects.path``) and ``plan_id`` (``projects.plan_id``). Without a
       store, ``root``/``plan_id`` stay ``None`` unless the id equals the
       environment's project id, in which case the environment values are
       reused (same project, so safe).
    2. Otherwise ``AGENTIC_PROJECT_ID`` from ``env`` (default ``os.environ``) is
       used as-is with ``overridden=False``. When a store is given the id is
       still validated against the registry so an unknown id fails fast.
    3. Otherwise :class:`ProjectResolutionError` is raised naming
       ``AGENTIC_PROJECT_ID``, ``AGENTIC_PROJECT_ROOT`` and ``AGENTIC_PLAN_ID``
       (and the valid project ids when a store is available). There is never a
       default project or a silent fallback.

    ``store`` accepts a ``ProjectRepository`` or a ``SqliteStore``-like. The
    import needed to wrap the latter happens lazily so this module stays
    stdlib-only at import time.
    """
    env_context = get_env_project_context(env)
    repository = _project_repository(store) if store is not None else None
    valid_ids = _valid_project_ids(repository) if repository is not None else []

    argument_text = _clean(argument)
    if argument_text is not None:
        overridden = (
            env_context is not None and env_context.project_id != argument_text
        )
        root: str | None = None
        plan_id: str | None = None
        if repository is not None:
            record = repository.get_project(argument_text)
            if record is None:
                raise _unknown_project_error(argument_text, valid_ids)
            root = _clean(record.get("path"))
            plan_id = _clean(record.get("plan_id"))
        elif env_context is not None and env_context.project_id == argument_text:
            root = env_context.root
            plan_id = env_context.plan_id
        return ProjectContext(
            project_id=argument_text,
            root=root,
            plan_id=plan_id,
            overridden=overridden,
        )

    if env_context is not None:
        if repository is not None and repository.get_project(env_context.project_id) is None:
            raise _unknown_project_error(env_context.project_id, valid_ids)
        return env_context

    raise _missing_project_error(valid_ids)


# -- context echo --------------------------------------------------------


def format_project_context(
    context: ProjectContext,
    *,
    env_project_id: str | None = None,
) -> str:
    """Render the resolved context as the leading tool-result echo line.

    Format: ``project=<id> root=<path> plan_id=<plan_id>`` with ``-`` for any
    unknown value, and `` override=explicit env_project=<AGENTIC_PROJECT_ID>``
    appended when an explicit argument overrode a different environment value.
    """
    line = (
        f"project={context.project_id} "
        f"root={context.root or '-'} "
        f"plan_id={context.plan_id or '-'}"
    )
    if context.overridden:
        line += f" override=explicit env_project={env_project_id or '-'}"
    return line


# -- environment export (session owner only) -----------------------------


def export_project_context(
    context: ProjectContext | None,
    env: MutableMapping[str, str] | None = None,
) -> MutableMapping[str, str]:
    """Publish (or clear) the active project into a process environment mapping.

    This is the single writer of the ``AGENTIC_PROJECT_*`` variables in the
    codebase; only the process that owns the session (``Cli`` on ``/project``)
    calls it. ``env`` defaults to ``os.environ``. Values that are unknown are
    removed rather than left stale, so a previous project's root or plan id can
    never leak into the next child. ``context=None`` clears all three keys.
    """
    target = os.environ if env is None else env
    if context is None:
        for key in PROJECT_ENV_KEYS:
            target.pop(key, None)
        return target
    target[ENV_PROJECT_ID] = context.project_id
    if context.root:
        target[ENV_PROJECT_ROOT] = context.root
    else:
        target.pop(ENV_PROJECT_ROOT, None)
    if context.plan_id:
        target[ENV_PLAN_ID] = context.plan_id
    else:
        target.pop(ENV_PLAN_ID, None)
    return target


# -- child process plumbing --------------------------------------------


def build_project_child_env(
    context: ProjectContext | None,
    *,
    base_env: Mapping[str, str] | None = None,
    run_id: str | None = None,
    parent_run_id: str | None = None,
) -> dict[str, str]:
    """Return an explicit child-environment snapshot for a spawn.

    The snapshot is built from ``base_env`` (default ``os.environ``) which is
    copied, never mutated. When ``run_id`` is supplied the run-id plumbing is
    delegated to ``runtime.run_context.build_child_env`` so there is one run-id
    builder in the codebase. When the caller is *not* minting a new run (the
    tool call path), it passes no ``run_id`` and the child inherits
    ``AGENTIC_RUN_ID`` / ``AGENTIC_PARENT_RUN_ID`` unchanged.

    ``context`` then sets ``AGENTIC_PROJECT_ID`` and, when known, the root and
    plan id, popping an unknown value so a stale inherited value for a different
    project can never leak. ``context=None`` leaves the snapshot untouched (the
    no-project and best-effort ``run_agent`` case).
    """
    base = dict(os.environ if base_env is None else base_env)
    if run_id is not None:
        from runtime.run_context import build_child_env

        base = build_child_env(
            run_id=run_id, parent_run_id=parent_run_id, base_env=base
        )
    if context is None:
        return base
    base[ENV_PROJECT_ID] = context.project_id
    if context.root:
        base[ENV_PROJECT_ROOT] = context.root
    else:
        base.pop(ENV_PROJECT_ROOT, None)
    if context.plan_id:
        base[ENV_PLAN_ID] = context.plan_id
    else:
        base.pop(ENV_PLAN_ID, None)
    return base


_CHILD_PROJECT_CONTEXT: contextvars.ContextVar[ProjectContext | None] = (
    contextvars.ContextVar("agentic_child_project_context", default=None)
)


@contextlib.contextmanager
def child_project_context(
    context: ProjectContext | None,
) -> Iterator[ProjectContext | None]:
    """Bind ``context`` as the pending child project for the current call.

    ``src/tools/cli_tools.py`` wraps its runner invocation in this scope because
    the injected runner contract fixes ``_run_command``'s four-argument
    signature, so the resolved context cannot be passed as an argument. The
    variable is reset on exit.
    """
    token = _CHILD_PROJECT_CONTEXT.set(context)
    try:
        yield context
    finally:
        _CHILD_PROJECT_CONTEXT.reset(token)


def current_child_project_context() -> ProjectContext | None:
    """Return the scoped pending child project context, or ``None``."""
    return _CHILD_PROJECT_CONTEXT.get()


def effective_child_project_context(
    env: Mapping[str, str] | None = None,
) -> ProjectContext | None:
    """Return the scoped child context, falling back to the environment's.

    Used by ``cli_tools._run_command`` so a direct call with no ambient scope
    still picks up ``AGENTIC_PROJECT_ID`` from the process environment.
    """
    scoped = current_child_project_context()
    if scoped is not None:
        return scoped
    return get_env_project_context(env)
