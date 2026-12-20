"""In-memory project-to-conversation registry for the CLI session (ADR 0004).

Implements ``docs/decisions/0004-project-conversation-registry.md``: the main
process keeps a plain Python dict mapping a project id to the master agent's
conversation thread id, for the lifetime of the process (session) only.

* The thread id is deterministic — ``master:<project_id>``, and
  ``master:default`` for the no-project bucket. :meth:`ConversationRegistry.
  thread_id_for` returns the existing mapping or creates the entry on first
  use, and never returns the bare ``master`` thread id.
* The dict — not the thread id string — is the source of truth for *which
  conversations exist in this session*: it carries the per-entry metadata
  (``thread_id``, ``created_at``, ``last_used_at``) and is what the session
  enumerates and resets.
* The conversation state itself stays in the master agent's ``MemorySaver``
  checkpointer, keyed by that thread id. Nothing is persisted across sessions:
  there is no SQLite table, no checkpointer change and no eviction policy (one
  entry per visited project is negligible for a session).

This module is deliberately pure stdlib at import time so a bare ``Cli()``
keeps working with no storage or telemetry wiring.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional

#: Prefix of every conversation thread id owned by the registry.
_THREAD_ID_PREFIX = "master:"

#: Bucket name used when no project is selected (``project_id is None``).
_DEFAULT_PROJECT_NAME = "default"

#: Thread id of the no-project bucket: ``master:default``.
DEFAULT_THREAD_ID = f"{_THREAD_ID_PREFIX}{_DEFAULT_PROJECT_NAME}"


def _normalise(project_id: Optional[str]) -> Optional[str]:
    """Return the registry key for ``project_id``: stripped, blank -> ``None``."""
    if project_id is None:
        return None
    text = str(project_id).strip()
    return text or None


def _thread_id(project_id: Optional[str]) -> str:
    """Return the deterministic thread id for a normalised project key."""
    return f"{_THREAD_ID_PREFIX}{project_id or _DEFAULT_PROJECT_NAME}"


@dataclass
class ConversationEntry:
    """One session conversation: the thread id and its usage metadata.

    Attributes:
        project_id: The project the conversation belongs to, or ``None`` for the
            default bucket holding free-form turns typed before ``/project``.
        thread_id: The master-agent thread id (``master:<project_id>``).
        created_at: Clock reading when the entry was first created.
        last_used_at: Clock reading of the most recent :meth:`thread_id_for`.
    """

    project_id: Optional[str]
    thread_id: str
    created_at: float
    last_used_at: float


class ConversationRegistry:
    """In-memory ``project_id -> conversation thread id`` map for one session.

    ``clock`` supplies the per-entry timestamps (injectable for tests) and
    ``reset_thread`` is an optional hook called with a dropped thread id so the
    session owner can clear the matching checkpoint
    (``MasterAgent.reset(thread_id=...)``) without the registry knowing about
    the agent.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.time,
        reset_thread: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._entries: Dict[Optional[str], ConversationEntry] = {}
        self._clock = clock
        self._reset_thread = reset_thread

    # -- lookup and creation ----------------------------------------------

    def thread_id_for(self, project_id: Optional[str]) -> str:
        """Return the thread id for ``project_id``, creating the entry on first use.

        ``None`` (or a blank id) is the default bucket, ``master:default``. The
        returned id is always ``master:<something>``; the bare ``master`` thread
        id is never returned. A repeat call for the same project returns the
        same id and refreshes ``last_used_at``.
        """
        key = _normalise(project_id)
        now = float(self._clock())
        entry = self._entries.get(key)
        if entry is None:
            entry = ConversationEntry(
                project_id=key,
                thread_id=_thread_id(key),
                created_at=now,
                last_used_at=now,
            )
            self._entries[key] = entry
        else:
            entry.last_used_at = now
        return entry.thread_id

    def conversation(self, project_id: Optional[str]) -> Optional[ConversationEntry]:
        """Return the existing entry for ``project_id`` without creating it."""
        return self._entries.get(_normalise(project_id))

    # -- enumeration -------------------------------------------------------

    def conversations(self) -> List[ConversationEntry]:
        """Return this session's conversations, default bucket first."""
        return sorted(
            self._entries.values(),
            key=lambda entry: (entry.project_id is not None, entry.project_id or ""),
        )

    # -- per-project reset -------------------------------------------------

    def reset(self, project_id: Optional[str] = None) -> Optional[str]:
        """Drop one project's conversation, returning the thread id it used.

        Only the named project's entry is removed: every other conversation in
        the session is untouched. ``None`` drops the no-project bucket. Returns
        ``None`` when there was no entry. When a ``reset_thread`` hook was
        supplied it is called with the dropped thread id so the checkpoint
        history for that thread is cleared too.
        """
        entry = self._entries.pop(_normalise(project_id), None)
        if entry is None:
            return None
        if self._reset_thread is not None:
            self._reset_thread(entry.thread_id)
        return entry.thread_id
