"""Small, explicit routing API for declarative conditional transitions.

This module is the *public verb surface* for routing.  It sits on top of
:mod:`dag_schema.conditions` (which owns predicate registration and safe
expression evaluation) and exposes a deliberately tiny vocabulary so callers
and tests can reason about routing without touching the compiler:

``route``
    Evaluate a single condition against a state mapping and return the raw
    route key produced by the predicate/expression.

``resolve_route``
    Evaluate a condition and resolve the resulting route key to a concrete
    target node id (or ``END``), applying the transition's ``routes`` mapping
    and ``default`` fallback.

``RoutingTable``
    An ordered collection of :class:`RoutingRule` objects keyed by source node.
    It is the in-memory equivalent of the YAML ``conditionals:`` block and is
    what the compiler consumes when wiring ``add_conditional_edges``.

``build_routing_table``
    Build a :class:`RoutingTable` from a normalized :class:`~dag_schema.types.Dag`.

Design rules
------------
1. **Predicates stay testable in isolation.**  A rule only stores a condition
   *string* plus a routes mapping; evaluation is delegated to
   :func:`dag_schema.conditions.evaluate_condition`, so a predicate can be
   unit-tested directly against the registry without building a graph.
2. **Deterministic.**  Evaluation is a pure function of ``(condition, state)``;
   no I/O, no randomness, no mutation of the input state.
3. **Explicit.**  Unknown route keys fall back to the rule's ``default`` and
   then to ``END`` — never to an implicit "first route".
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Optional, Tuple

from .conditions import (
    ConditionError,
    PredicateRegistry,
    default_predicate_registry,
    evaluate_condition,
)
from .types import END, ConditionalTransition, Dag, normalize_route_key

#: The routing verbs understood by this module.
ROUTING_VERBS: Tuple[str, ...] = ("route", "resolve_route")


class RoutingError(ValueError):
    """Raised when a routing rule is malformed or cannot be resolved."""


@dataclass(frozen=True)
class RoutingRule:
    """A single conditional transition expressed as data.

    Attributes
    ----------
    source:
        The node id the rule applies to (the ``from`` of a conditional edge).
    condition:
        A named predicate reference or a small expression string (see
        :mod:`dag_schema.conditions`).
    routes:
        Mapping of route key -> target node id (or ``END``).
    default:
        Optional fallback target used when the evaluated route key is not in
        ``routes``.  When ``None`` an unmatched key resolves to ``END``.
    """

    source: str
    condition: str
    routes: Mapping[str, str] = field(default_factory=dict)
    default: Optional[str] = None

    def __post_init__(self) -> None:
        if not self.source:
            raise RoutingError("routing rule requires a non-empty source node id")
        if not isinstance(self.condition, str) or not self.condition.strip():
            raise RoutingError(
                f"routing rule for {self.source!r} requires a non-empty condition"
            )
        normalized: Dict[str, str] = {}
        for key, target in dict(self.routes or {}).items():
            normalized[normalize_route_key(key)] = target
        object.__setattr__(self, "routes", normalized)

    def route(self, state: Mapping[str, Any], registry: Optional[PredicateRegistry] = None) -> str:
        """Evaluate the condition and return the raw route key."""
        return route(self.condition, state, registry=registry)

    def resolve(
        self, state: Mapping[str, Any], registry: Optional[PredicateRegistry] = None
    ) -> str:
        """Evaluate the condition and resolve it to a target node id / ``END``."""
        return resolve_route(self, state, registry=registry)

    def to_transition(self) -> ConditionalTransition:
        """Return the equivalent :class:`~dag_schema.types.ConditionalTransition`."""
        return ConditionalTransition(
            source=self.source,
            condition=self.condition,
            routes=dict(self.routes),
            default=self.default,
        )


class RoutingTable:
    """An ordered collection of :class:`RoutingRule` objects keyed by source.

    The table is the in-memory form of the YAML ``conditionals:`` block.  It
    supports lookup by source node and evaluation of a single source's rule.
    """

    def __init__(self, rules: Optional[Mapping[str, RoutingRule]] = None) -> None:
        self._rules: Dict[str, RoutingRule] = dict(rules or {})

    def add(self, rule: RoutingRule) -> None:
        """Register ``rule``; a later rule for the same source replaces it."""
        if not isinstance(rule, RoutingRule):
            raise RoutingError(f"expected a RoutingRule, got {type(rule).__name__}")
        self._rules[rule.source] = rule

    def add_many(self, rules: Any) -> None:
        for rule in rules or ():
            self.add(rule)

    def has(self, source: str) -> bool:
        return source in self._rules

    def get(self, source: str) -> RoutingRule:
        try:
            return self._rules[source]
        except KeyError:
            raise RoutingError(
                f"no routing rule for source {source!r}; known sources: {list(self.sources())}"
            ) from None

    def sources(self) -> Tuple[str, ...]:
        return tuple(self._rules)

    def rules(self) -> Tuple[RoutingRule, ...]:
        return tuple(self._rules.values())

    def resolve(
        self,
        source: str,
        state: Mapping[str, Any],
        registry: Optional[PredicateRegistry] = None,
    ) -> str:
        """Resolve the rule for ``source`` against ``state``."""
        return self.get(source).resolve(state, registry=registry)

    def to_transitions(self) -> Tuple[ConditionalTransition, ...]:
        return tuple(rule.to_transition() for rule in self._rules.values())


# ---------------------------------------------------------------------------
# Verbs
# ---------------------------------------------------------------------------
def route(
    condition: str,
    state: Mapping[str, Any],
    registry: Optional[PredicateRegistry] = None,
) -> str:
    """Evaluate ``condition`` against ``state`` and return the raw route key.

    ``condition`` may be a named predicate reference (resolved through
    ``registry``) or a small expression string.  This is the lowest-level
    routing verb and is fully deterministic.
    """
    return evaluate_condition(condition, state, registry)


def resolve_route(
    rule: RoutingRule,
    state: Mapping[str, Any],
    registry: Optional[PredicateRegistry] = None,
) -> str:
    """Resolve ``rule`` against ``state`` to a target node id (or ``END``).

    The evaluated route key is normalized and looked up in ``rule.routes``.
    An unmatched key falls back to ``rule.default`` and finally to ``END``.
    """
    if not isinstance(rule, RoutingRule):
        raise RoutingError(f"expected a RoutingRule, got {type(rule).__name__}")
    key = normalize_route_key(route(rule.condition, state, registry=registry))
    if key in rule.routes:
        return rule.routes[key]
    if rule.default is not None:
        return rule.default
    return END


def build_routing_table(
    dag: Dag,
    registry: Optional[PredicateRegistry] = None,
) -> RoutingTable:
    """Build a :class:`RoutingTable` from a normalized :class:`Dag`.

    ``registry`` is accepted for symmetry with the compiler but is not used
    during construction (conditions are validated at load time); it is kept so
    callers can pass the same registry they will evaluate with.
    """
    table = RoutingTable()
    for transition in dag.conditionals:
        table.add(
            RoutingRule(
                source=transition.source,
                condition=transition.condition,
                routes=dict(transition.routes),
                default=transition.default,
            )
        )
    return table


__all__ = [
    "ROUTING_VERBS",
    "RoutingError",
    "RoutingRule",
    "RoutingTable",
    "build_routing_table",
    "resolve_route",
    "route",
]
