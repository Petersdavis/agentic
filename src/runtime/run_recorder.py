"""Best-effort recorder facade over :class:`storage.run_store.RunStore`.

Instrumentation must never be able to fail or slow down the pipeline it
observes, so every write goes through one of the three wrappers here:

* :func:`safe_create_run` - open a run row, returning its ``run_id``.
* :func:`safe_finish_run` - close a run row with a terminal status.
* :func:`safe_append_event` - append one ``run_events`` row.

Each wrapper delegates straight to the injected ``RunStore`` (duck typed: the
store is constructed by the caller and never located, configured, or built
here), catches only :class:`Exception` --- never :class:`BaseException` --- logs
a warning with ``exc_info=True``, and returns a falsy sentinel. No retries, no
sleeps, no blocking: one attempt, then out of the way.

Payload enforcement stays a single enforcement point inside ``RunStore``:
``append_event`` -> ``prepare_event_payload`` validates the kind and applies the
per-kind caps and the 32768-byte limit. An unknown kind therefore raises
``ValueError`` there, and this facade swallows it (ADR 0001). Event payload
contents are never logged; only the run id and kind are.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from runtime.run_context import get_current_run_id

if TYPE_CHECKING:  # pragma: no cover - import cycle avoidance, typing only
    from storage.run_store import RunStore

LOGGER = logging.getLogger(__name__)


def safe_create_run(store: RunStore, *args: Any, **kwargs: Any) -> str | None:
    """Create a run row best-effort; return its ``run_id`` or ``None``.

    Every argument is forwarded unchanged to ``store.create_run``.
    """
    try:
        return store.create_run(*args, **kwargs)
    except Exception:  # noqa: BLE001 - instrumentation must never fail the pipeline
        LOGGER.warning("run recorder: create_run failed", exc_info=True)
        return None


def safe_finish_run(
    store: RunStore, run_id: str, status: str, error: str | None = None
) -> bool:
    """Close a run row best-effort; return whether the row moved to ``status``.

    Delegates to ``store.close_run(run_id, status, error=error)``. A falsy
    result (already terminal, or an unknown ``run_id``) is a normal outcome and
    is passed straight back; only a raised exception is logged and mapped to
    ``False``.
    """
    try:
        return bool(store.close_run(run_id, status, error=error))
    except Exception:  # noqa: BLE001 - instrumentation must never fail the pipeline
        LOGGER.warning(
            "run recorder: close_run failed for run_id=%s status=%s",
            run_id,
            status,
            exc_info=True,
        )
        return False


def safe_append_event(
    store: RunStore,
    kind: str,
    payload: Mapping[str, Any],
    *,
    run_id: str | None = None,
) -> bool:
    """Append one event best-effort; report whether it was written.

    An explicit ``run_id`` wins; otherwise the run id is read from this process's
    run context (:func:`runtime.run_context.get_current_run_id`). With neither,
    the event is dropped at debug level and ``RunStore`` is never called.
    """
    resolved_run_id = run_id if run_id is not None else get_current_run_id()
    if not resolved_run_id:
        LOGGER.debug(
            "run recorder: no run id resolved, dropping kind=%s event", kind
        )
        return False
    try:
        store.append_event(run_id=resolved_run_id, kind=kind, payload=payload)
    except Exception:  # noqa: BLE001 - instrumentation must never fail the pipeline
        LOGGER.warning(
            "run recorder: append_event failed for run_id=%s kind=%s",
            resolved_run_id,
            kind,
            exc_info=True,
        )
        return False
    return True
