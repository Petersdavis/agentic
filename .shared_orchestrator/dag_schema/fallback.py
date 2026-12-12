"""Temporary compatibility fallback for the YAML DAG migration.

The YAML pipeline at ``pipelines/orchestrator.yaml`` compiled by
:class:`dag_schema.compiler.DagCompiler` is the *primary* implementation of the
orchestrator workflow.  This module is the **only** remaining piece of
migration scaffolding: a deliberately small, opt-in escape hatch that lets an
operator fall back to the bundled pipeline when a project ships a broken or
incompatible ``pipelines/orchestrator.yaml``.

Design rules
------------
1. **Opt-in for the loud path.**  Setting :data:`FALLBACK_ENV_VAR` to a truthy
   value (``1``/``true``/``yes``/``on``) makes every fallback activation emit a
   :class:`DeprecationWarning` so it cannot silently become permanent.
   :func:`fallback_status` exposes the configuration for tests and diagnostics.
2. **No legacy graph.**  The fallback does *not* resurrect the hand-wired
   ``add_node`` / ``add_edge`` graph that the migration deleted.  It re-loads
   the pipeline bundled with the orchestrator package, so there is still a
   single source of truth (YAML) and a single execution path (the compiler).
3. **Never breaks a project.**  A project that ships its own
   ``pipelines/orchestrator.yaml`` always uses it.  A project without one keeps
   working against the bundled pipeline (the pre-migration behaviour); the
   warning is what marks that substitution as temporary.
4. **Removal is a one-liner.**  When parity is confirmed for every project,
   delete this module and the ``resolve_pipeline_path`` call in ``graph.py``;
   nothing else depends on it.

Usage
-----
.. code-block:: bash

    # Temporary escape hatch during migration:
    AGENTIC_DAG_FALLBACK=1 pdm run python .shared_orchestrator/main.py options

.. code-block:: python

    from dag_schema.fallback import fallback_enabled, resolve_pipeline_path

    path = resolve_pipeline_path(project_pipeline, bundled_pipeline)
"""

from __future__ import annotations

import os
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Union

PathLike = Union[str, Path]

#: Environment variable that opts into the temporary fallback path.
FALLBACK_ENV_VAR = "AGENTIC_DAG_FALLBACK"

#: Values accepted as "enabled" for :data:`FALLBACK_ENV_VAR`.
TRUTHY_VALUES = frozenset({"1", "true", "yes", "on", "y", "t"})

#: Warning category used for every fallback activation.
FALLBACK_WARNING_CATEGORY = DeprecationWarning

#: Human-readable notice emitted whenever the fallback is used.
FALLBACK_NOTICE = (
    "YAML DAG fallback path activated: the project pipeline could not be used, "
    "so the pipeline bundled with the orchestrator package was loaded instead. "
    "This compatibility path is temporary and will be removed once the YAML "
    f"pipeline is stable for every project (unset {FALLBACK_ENV_VAR} to disable)."
)


class FallbackError(RuntimeError):
    """Raised when the fallback is requested but cannot be satisfied."""


@dataclass(frozen=True)
class FallbackStatus:
    """Snapshot of the fallback configuration.

    Attributes
    ----------
    enabled:
        Whether the fallback is opted in via :data:`FALLBACK_ENV_VAR`.
    env_var:
        The environment variable consulted.
    raw_value:
        The raw environment value (``None`` when unset).
    """

    enabled: bool
    env_var: str = FALLBACK_ENV_VAR
    raw_value: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "enabled": self.enabled,
            "env_var": self.env_var,
            "raw_value": self.raw_value,
        }


def fallback_enabled(environ: Optional[dict] = None) -> bool:
    """Return True when the temporary fallback path is opted in.

    ``environ`` defaults to :data:`os.environ`; tests pass an explicit mapping
    so they never mutate the real environment.
    """
    source = os.environ if environ is None else environ
    raw = source.get(FALLBACK_ENV_VAR)
    if raw is None:
        return False
    return str(raw).strip().lower() in TRUTHY_VALUES


def fallback_status(environ: Optional[dict] = None) -> FallbackStatus:
    """Return a :class:`FallbackStatus` describing the current configuration."""
    source = os.environ if environ is None else environ
    raw = source.get(FALLBACK_ENV_VAR)
    return FallbackStatus(
        enabled=fallback_enabled(source),
        env_var=FALLBACK_ENV_VAR,
        raw_value=raw,
    )


def warn_fallback(reason: str = "") -> None:
    """Emit the deprecation warning that marks the fallback as temporary."""
    message = FALLBACK_NOTICE if not reason else f"{FALLBACK_NOTICE} Reason: {reason}"
    warnings.warn(message, FALLBACK_WARNING_CATEGORY, stacklevel=3)


def resolve_pipeline_path(
    project_pipeline: Optional[PathLike],
    bundled_pipeline: PathLike,
    *,
    environ: Optional[dict] = None,
) -> Path:
    """Resolve which pipeline YAML to load, applying the temporary fallback.

    Parameters
    ----------
    project_pipeline:
        The project-specific pipeline path (``<repo_root>/pipelines/orchestrator.yaml``)
        or ``None`` when the project does not ship one.
    bundled_pipeline:
        The pipeline bundled with the orchestrator package.  Used when
        ``project_pipeline`` is missing.
    environ:
        Environment mapping consulted for :data:`FALLBACK_ENV_VAR`.

    Returns
    -------
    Path
        The pipeline to load.  A project pipeline that exists always wins.
        When it is missing the bundled pipeline is used: silently when the
        fallback is disabled (the pre-migration behaviour, so projects without
        their own pipeline keep working) and with a
        :class:`DeprecationWarning` when it is explicitly enabled.
    """
    bundled = Path(bundled_pipeline)
    if project_pipeline is not None:
        candidate = Path(project_pipeline)
        if candidate.exists():
            return candidate
        if fallback_enabled(environ):
            warn_fallback(f"project pipeline {candidate} is missing")
        return bundled
    if not bundled.exists():
        raise FallbackError(f"bundled pipeline {bundled} does not exist")
    return bundled


__all__ = [
    "FALLBACK_ENV_VAR",
    "FALLBACK_NOTICE",
    "FALLBACK_WARNING_CATEGORY",
    "TRUTHY_VALUES",
    "FallbackError",
    "FallbackStatus",
    "fallback_enabled",
    "fallback_status",
    "resolve_pipeline_path",
    "warn_fallback",
]
