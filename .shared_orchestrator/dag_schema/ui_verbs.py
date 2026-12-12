"""Minimal verb surface derived from the current orchestrator behaviour.

Pinned decision
---------------
The runtime in ``.shared_orchestrator/main.py`` + ``graph.py`` only ever does
five things to a pipeline run:

1. **advance** — move to the next node (unconditional edge);
2. **branch** — pick the next node from a condition (conditional edge);
3. **pause** — stop and wait for a human decision (``interrupt``);
4. **halt** — end the run (``END``);
5. **retry** — re-enter a node, bounded by the circuit breaker.

Everything else the orchestrator does (LLM calls, SQL, workspace edits,
memory lookups, review) is *node behaviour*, already covered by the generic
verbs in :mod:`dag_schema.verbs`.  This module therefore defines the minimal
**control-flow** verb set a UI needs in order to edit a pipeline without
losing execution semantics, and derives it from the actual pipeline document.

Verb catalogue
--------------
``advance``
    Unconditional transition (``edges:`` entry).  No condition, no routes.
``branch``
    Conditional transition (``conditionals:`` entry).  Requires a condition
    and at least one route.
``pause``
    Human-in-the-loop interrupt.  A node whose verb is ``human_review`` (or
    that declares a ``timeout.on_timeout`` route) pauses the run.
``halt``
    Terminal transition.  A route/edge whose target is ``__end__``.
``retry``
    Bounded re-entry.  A node with ``retry.max_attempts > 1`` or a
    ``retry.on_exhausted`` route.

The verbs are *derived*, not declared: :func:`derive_control_verbs` inspects a
pipeline document and reports which verbs it uses, so the UI can offer exactly
the controls the pipeline needs and the backend can reject a save that
introduces a control verb the runtime does not understand.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Tuple

from .types import END, normalize_target

#: The minimal control-flow verb set.
CONTROL_VERBS: Tuple[str, ...] = ("advance", "branch", "pause", "halt", "retry")

#: Verb name -> short human description.
CONTROL_VERB_DESCRIPTIONS: Dict[str, str] = {
    "advance": "Unconditional transition to the next node.",
    "branch": "Conditional transition: evaluate a condition and pick a route.",
    "pause": "Human-in-the-loop interrupt that waits for a decision.",
    "halt": "Terminal transition that ends the run.",
    "retry": "Bounded re-entry into a node (circuit breaker).",
}

#: Node verbs that pause the run for a human decision.
PAUSE_VERBS: Tuple[str, ...] = ("human_review",)


@dataclass(frozen=True)
class ControlVerbUsage:
    """Where a single control verb is used in a pipeline document."""

    verb: str
    locations: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {"verb": self.verb, "locations": list(self.locations)}


@dataclass(frozen=True)
class ControlVerbReport:
    """The control verbs a pipeline document uses, with their locations."""

    usages: Dict[str, ControlVerbUsage] = field(default_factory=dict)

    def verbs(self) -> Tuple[str, ...]:
        return tuple(sorted(self.usages))

    def has(self, verb: str) -> bool:
        return verb in self.usages

    def locations(self, verb: str) -> Tuple[str, ...]:
        usage = self.usages.get(verb)
        return usage.locations if usage else ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "verbs": list(self.verbs()),
            "usages": {name: usage.to_dict() for name, usage in self.usages.items()},
        }


def control_verb_catalogue() -> Dict[str, Dict[str, Any]]:
    """Return the control verb catalogue as plain dicts (for docs / UI)."""
    return {
        name: {"name": name, "description": CONTROL_VERB_DESCRIPTIONS[name]}
        for name in CONTROL_VERBS
    }


def is_control_verb(name: Any) -> bool:
    """Return True when ``name`` is a known control verb."""
    return isinstance(name, str) and name in CONTROL_VERBS


def derive_control_verbs(doc: Mapping[str, Any]) -> ControlVerbReport:
    """Derive the control verbs used by a pipeline document.

    ``doc`` is a raw YAML-shaped mapping (or the ``execution`` block of a UI
    document).  The report lists every control verb the pipeline uses together
    with the paths that use it, e.g.
    ``branch -> ("conditionals[0]", "conditionals[1]", ...)``.
    """
    if not isinstance(doc, Mapping):
        raise ValueError(f"expected a mapping, got {type(doc).__name__}")
    locations: Dict[str, List[str]] = {verb: [] for verb in CONTROL_VERBS}

    for index, raw in enumerate(doc.get("edges") or ()):
        if not isinstance(raw, Mapping):
            continue
        path = f"edges[{index}]"
        locations["advance"].append(path)
        if normalize_target(raw.get("to")) == END:
            locations["halt"].append(path)

    for index, raw in enumerate(doc.get("conditionals") or ()):
        if not isinstance(raw, Mapping):
            continue
        path = f"conditionals[{index}]"
        locations["branch"].append(path)
        routes = raw.get("routes")
        targets: List[Any] = []
        if isinstance(routes, Mapping):
            targets.extend(routes.values())
        if raw.get("default") is not None:
            targets.append(raw.get("default"))
        if any(normalize_target(t) == END for t in targets):
            locations["halt"].append(path)

    for index, raw in enumerate(doc.get("nodes") or ()):
        if not isinstance(raw, Mapping):
            continue
        node_id = raw.get("id")
        path = f"nodes[{node_id if node_id is not None else index}]"
        if raw.get("verb") in PAUSE_VERBS:
            locations["pause"].append(path)
        timeout = raw.get("timeout")
        if isinstance(timeout, Mapping) and timeout.get("on_timeout") is not None:
            locations["pause"].append(f"{path}.timeout")
        retry = raw.get("retry")
        if isinstance(retry, Mapping):
            attempts = retry.get("max_attempts", 1)
            if isinstance(attempts, int) and not isinstance(attempts, bool) and attempts > 1:
                locations["retry"].append(f"{path}.retry")
            if retry.get("on_exhausted") is not None:
                locations["retry"].append(f"{path}.retry.on_exhausted")

    usages = {
        verb: ControlVerbUsage(verb=verb, locations=tuple(paths))
        for verb, paths in locations.items()
        if paths
    }
    return ControlVerbReport(usages=usages)


def validate_control_verbs(doc: Mapping[str, Any]) -> Tuple[str, ...]:
    """Return human-readable problems with the control verbs in ``doc``.

    An empty tuple means the control-flow surface is well formed:

    * every ``edges:`` entry is a plain ``advance`` (no condition/routes);
    * every ``conditionals:`` entry is a ``branch`` with a condition and at
      least one route;
    * every ``retry`` block has ``max_attempts >= 1``;
    * every ``pause`` node declares a ``human_review`` verb or a
      ``timeout.on_timeout`` route.
    """
    if not isinstance(doc, Mapping):
        return (f"expected a mapping, got {type(doc).__name__}",)
    problems: List[str] = []

    for index, raw in enumerate(doc.get("edges") or ()):
        if not isinstance(raw, Mapping):
            problems.append(f"edges[{index}]: expected a mapping")
            continue
        if raw.get("condition") is not None or raw.get("routes") is not None:
            problems.append(
                f"edges[{index}]: an 'advance' edge must not declare a condition or routes; "
                "use a 'branch' (conditionals:) entry instead"
            )

    for index, raw in enumerate(doc.get("conditionals") or ()):
        if not isinstance(raw, Mapping):
            problems.append(f"conditionals[{index}]: expected a mapping")
            continue
        condition = raw.get("condition")
        if not isinstance(condition, str) or not condition.strip():
            problems.append(f"conditionals[{index}]: a 'branch' requires a condition")
        routes = raw.get("routes")
        if not isinstance(routes, Mapping) or not routes:
            problems.append(f"conditionals[{index}]: a 'branch' requires at least one route")

    for index, raw in enumerate(doc.get("nodes") or ()):
        if not isinstance(raw, Mapping):
            problems.append(f"nodes[{index}]: expected a mapping")
            continue
        node_id = raw.get("id", index)
        retry = raw.get("retry")
        if isinstance(retry, Mapping):
            attempts = retry.get("max_attempts", 1)
            if isinstance(attempts, bool) or not isinstance(attempts, int) or attempts < 1:
                problems.append(
                    f"nodes[{node_id}].retry.max_attempts: a 'retry' requires an integer >= 1"
                )
        timeout = raw.get("timeout")
        if isinstance(timeout, Mapping) and timeout.get("on_timeout") is not None:
            if raw.get("verb") not in PAUSE_VERBS:
                problems.append(
                    f"nodes[{node_id}].timeout.on_timeout: only a 'pause' node "
                    f"({list(PAUSE_VERBS)}) may declare an on_timeout route"
                )
    return tuple(problems)


__all__ = [
    "CONTROL_VERBS",
    "CONTROL_VERB_DESCRIPTIONS",
    "PAUSE_VERBS",
    "ControlVerbReport",
    "ControlVerbUsage",
    "control_verb_catalogue",
    "derive_control_verbs",
    "is_control_verb",
    "validate_control_verbs",
]
