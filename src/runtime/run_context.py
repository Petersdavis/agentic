"""Run id generation and child run-context environment helpers.

Implements the vocabulary fixed by
``docs/decisions/0001-run-registry-contracts.md``: ``RUN_ID_PATTERN``,
``new_run_id()``, ``ENV_RUN_ID`` and ``ENV_PARENT_RUN_ID``, plus the lookup and
injection helpers (``get_current_run_id()``, ``build_child_env()``) that a
launcher and the run instrumentation share.

This module is deliberately pure stdlib (``os``, ``re``, ``uuid``, ``typing``):
a child process must be able to read its run context without importing the
storage layer or opening the registry database.
"""

from __future__ import annotations

import os
import re
import uuid
from typing import Mapping

#: Environment variable carrying the run id of the child itself.
ENV_RUN_ID = "AGENTIC_RUN_ID"

#: Environment variable carrying the run id of the launching (parent) run.
ENV_PARENT_RUN_ID = "AGENTIC_PARENT_RUN_ID"

#: Accepted-value regex for a run id: ``run_`` then 32 lowercase hex chars.
RUN_ID_PATTERN: re.Pattern[str] = re.compile(r"^run_[0-9a-f]{32}$")


def new_run_id() -> str:
    """Mint a fresh run id: ``run_`` followed by ``uuid.uuid4().hex``.

    Only the launching process may call this. A child process reads its run id
    from ``ENV_RUN_ID`` instead; minting one inside a child would silently
    orphan the inner run from its launcher's row.
    """
    return f"run_{uuid.uuid4().hex}"


def get_current_run_id(env: Mapping[str, str] | None = None) -> str | None:
    """Return this process's run id, or ``None`` when it has no run context.

    ``ENV_RUN_ID`` is the presence check: it must be set *and* match
    ``RUN_ID_PATTERN``. An absent, empty, or malformed value means the process
    has no run context, and ``ENV_PARENT_RUN_ID`` alone never creates one.
    ``env`` defaults to ``os.environ`` and is never mutated.
    """
    source = os.environ if env is None else env
    value = source.get(ENV_RUN_ID, "")
    if not value or RUN_ID_PATTERN.fullmatch(value) is None:
        return None
    return value


def build_child_env(
    *,
    run_id: str,
    parent_run_id: str | None = None,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return a new environment mapping for a child run.

    ``base_env`` (default ``os.environ``) is copied, never mutated: ``TRACEPARENT``
    and every unrelated variable are carried through unchanged and in order.
    ``ENV_RUN_ID`` is set to ``run_id``; ``ENV_PARENT_RUN_ID`` is set to
    ``parent_run_id``, or — when that is omitted — to the run id the calling
    process itself was launched with. Any ``ENV_PARENT_RUN_ID`` inherited from
    ``base_env`` is removed when no parent run id resolves, so a stale value
    cannot leak into an unrelated run.

    ``run_id`` is the id the launcher minted with :func:`new_run_id`; an empty
    value is rejected rather than silently injected.
    """
    if not run_id:
        raise ValueError("run_id must be a non-empty run id.")
    source = os.environ if base_env is None else base_env
    child_env = dict(source)
    resolved_parent = (
        get_current_run_id(source) if parent_run_id is None else parent_run_id
    )
    child_env[ENV_RUN_ID] = run_id
    if resolved_parent:
        child_env[ENV_PARENT_RUN_ID] = resolved_parent
    else:
        child_env.pop(ENV_PARENT_RUN_ID, None)
    return child_env
