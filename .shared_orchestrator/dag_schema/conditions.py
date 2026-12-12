"""Conditional routing: named predicate references *and* small expression strings.

Pinned decision
---------------
The YAML schema supports **both** representations and auto-detects which one a
``condition`` string uses:

1. **Named predicate reference** — a bare identifier such as
   ``review_approved``.  Predicates are registered in a
   :class:`PredicateRegistry` and are plain ``state -> route_key`` callables.
   This is the recommended form for anything non-trivial because it is
   testable in isolation and cannot be typo'd into a silent no-op.

2. **Small expression string** — a restricted boolean expression such as
   ``review_status == 'APPROVED'`` or
   ``current_task_id != '' and review_status not in ('COMPLETED', 'STALLED')``.
   Expressions are parsed with :mod:`ast` and evaluated against the state dict
   with a strict allow-list (comparisons, boolean ops, ``in``/``not in``,
   literals, names, ``.get`` on names).  No attribute access, no calls other
   than ``.get``, no comprehensions, no lambdas.

Both forms return a *route key* (a string).  Expression conditions return
``"true"``/``"false"``.  The route key is then looked up in the transition's
``routes`` mapping to find the target node id.

Detection rule: a condition is a *named reference* when it matches
``^[A-Za-z_][A-Za-z0-9_]*$`` **and** is not a reserved literal
(``true``/``false``/``none``).  Everything else is parsed as an expression.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

#: Regex matching a bare identifier (a candidate named predicate reference).
_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

#: Identifiers that are literals, not predicate names.
_RESERVED_LITERALS = {"true", "false", "none", "null"}

#: Route keys produced by expression conditions.
EXPRESSION_TRUE = "true"
EXPRESSION_FALSE = "false"

#: Maximum length of an expression string (keeps conditions "small").
MAX_EXPRESSION_LENGTH = 400

#: AST node types permitted inside an expression.
_ALLOWED_AST_NODES: Tuple[type, ...] = (
    ast.Expression,
    ast.BoolOp,
    ast.And,
    ast.Or,
    ast.UnaryOp,
    ast.Not,
    ast.USub,
    ast.Compare,
    ast.Eq,
    ast.NotEq,
    ast.Lt,
    ast.LtE,
    ast.Gt,
    ast.GtE,
    ast.In,
    ast.NotIn,
    ast.Is,
    ast.IsNot,
    ast.Name,
    ast.Load,
    ast.Constant,
    ast.Tuple,
    ast.List,
    ast.Set,
    ast.Call,
    ast.Attribute,
    ast.keyword,
)

#: The only attribute name callable from an expression.
_ALLOWED_ATTRIBUTE = "get"

#: The only callable name permitted in an expression.
_ALLOWED_CALLABLE = "get"


class ConditionError(ValueError):
    """Raised when a condition string is malformed or unsafe."""


@dataclass(frozen=True)
class ConditionKind:
    """Classification of a condition string."""

    kind: str  # "predicate" | "expression"
    value: str


def classify_condition(condition: str) -> ConditionKind:
    """Return whether ``condition`` is a named predicate or an expression."""
    if not isinstance(condition, str) or not condition.strip():
        raise ConditionError("condition must be a non-empty string")
    text = condition.strip()
    if _IDENTIFIER_RE.match(text) and text.lower() not in _RESERVED_LITERALS:
        return ConditionKind(kind="predicate", value=text)
    return ConditionKind(kind="expression", value=text)


# ---------------------------------------------------------------------------
# Predicate registry
# ---------------------------------------------------------------------------
PredicateFn = Callable[[Mapping[str, Any]], str]


class PredicateRegistry:
    """Registry of named routing predicates.

    A predicate receives the current state mapping and returns a route key
    (a string).  Predicates must be deterministic and side-effect free.
    """

    def __init__(self, predicates: Optional[Mapping[str, PredicateFn]] = None) -> None:
        self._predicates: Dict[str, PredicateFn] = dict(predicates or {})

    def register(self, name: str, fn: PredicateFn) -> None:
        if not _IDENTIFIER_RE.match(name):
            raise ConditionError(f"predicate name {name!r} is not a valid identifier")
        if name.lower() in _RESERVED_LITERALS:
            raise ConditionError(f"predicate name {name!r} is a reserved literal")
        self._predicates[name] = fn

    def register_many(self, mapping: Mapping[str, PredicateFn]) -> None:
        for name, fn in mapping.items():
            self.register(name, fn)

    def has(self, name: str) -> bool:
        return name in self._predicates

    def names(self) -> Tuple[str, ...]:
        return tuple(sorted(self._predicates))

    def get(self, name: str) -> PredicateFn:
        try:
            return self._predicates[name]
        except KeyError:
            raise ConditionError(
                f"Unknown predicate {name!r}. Registered predicates: {list(self.names())}"
            ) from None

    def evaluate(self, name: str, state: Mapping[str, Any]) -> str:
        result = self.get(name)(state)
        if not isinstance(result, str):
            raise ConditionError(
                f"predicate {name!r} returned {type(result).__name__}, expected str route key"
            )
        return result


# ---------------------------------------------------------------------------
# Expression conditions
# ---------------------------------------------------------------------------
def _validate_ast(tree: ast.AST) -> None:
    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED_AST_NODES):
            raise ConditionError(
                f"disallowed syntax in condition expression: {type(node).__name__}"
            )
        if isinstance(node, ast.Attribute) and node.attr != _ALLOWED_ATTRIBUTE:
            raise ConditionError(
                f"disallowed attribute access '.{node.attr}' in condition expression"
            )
        if isinstance(node, ast.Call):
            func = node.func
            if not (isinstance(func, ast.Attribute) and func.attr == _ALLOWED_CALLABLE):
                raise ConditionError(
                    "only '.get(...)' calls are allowed in condition expressions"
                )
            if len(node.args) > 2:
                raise ConditionError(
                    "'.get(...)' in conditions accepts at most 2 positional args"
                )
            for kw in node.keywords:
                if kw.arg not in {"key", "default"}:
                    raise ConditionError(
                        "'.get(...)' in conditions accepts only 'key' and 'default'"
                    )


def compile_expression(condition: str) -> ast.Expression:
    """Parse and validate an expression condition, returning its AST."""
    text = condition.strip()
    if len(text) > MAX_EXPRESSION_LENGTH:
        raise ConditionError(
            f"condition expression too long ({len(text)} > {MAX_EXPRESSION_LENGTH} chars); "
            "use a named predicate instead"
        )
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError as exc:
        raise ConditionError(f"invalid condition expression {condition!r}: {exc.msg}") from None
    _validate_ast(tree)
    return tree


def _eval_node(node: ast.AST, state: Mapping[str, Any]) -> Any:
    if isinstance(node, ast.Expression):
        return _eval_node(node.body, state)
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        if node.id in {"true", "True"}:
            return True
        if node.id in {"false", "False"}:
            return False
        if node.id in {"none", "None", "null"}:
            return None
        return state.get(node.id)
    if isinstance(node, ast.Tuple):
        return tuple(_eval_node(e, state) for e in node.elts)
    if isinstance(node, ast.List):
        return [_eval_node(e, state) for e in node.elts]
    if isinstance(node, ast.Set):
        return {_eval_node(e, state) for e in node.elts}
    if isinstance(node, ast.UnaryOp):
        operand = _eval_node(node.operand, state)
        if isinstance(node.op, ast.Not):
            return not operand
        if isinstance(node.op, ast.USub):
            return -operand
        raise ConditionError(f"unsupported unary operator {type(node.op).__name__}")
    if isinstance(node, ast.BoolOp):
        values = [_eval_node(v, state) for v in node.values]
        if isinstance(node.op, ast.And):
            return all(values)
        return any(values)
    if isinstance(node, ast.Compare):
        left = _eval_node(node.left, state)
        for op, comparator in zip(node.ops, node.comparators):
            right = _eval_node(comparator, state)
            if not _compare(op, left, right):
                return False
            left = right
        return True
    if isinstance(node, ast.Call):
        # Only `<name>.get(key[, default])` is permitted.
        func = node.func
        assert isinstance(func, ast.Attribute)  # guaranteed by _validate_ast
        if isinstance(func.value, ast.Name) and func.value.id == "state":
            target: Any = state
        else:
            target = _eval_node(func.value, state)
        if not isinstance(target, Mapping):
            raise ConditionError("'.get(...)' target is not a mapping")
        positional = [_eval_node(arg, state) for arg in node.args]
        kwargs = {kw.arg: _eval_node(kw.value, state) for kw in node.keywords}
        if positional and "key" in kwargs:
            raise ConditionError("'.get(...)' received 'key' twice")
        key = positional[0] if positional else kwargs.get("key")
        if key is None:
            raise ConditionError("'.get(...)' requires a 'key' argument")
        if len(positional) > 1 and "default" in kwargs:
            raise ConditionError("'.get(...)' received 'default' twice")
        default = positional[1] if len(positional) > 1 else kwargs.get("default")
        return target.get(key, default)
    raise ConditionError(f"unsupported expression node {type(node).__name__}")


def _compare(op: ast.cmpop, left: Any, right: Any) -> bool:
    if isinstance(op, ast.Eq):
        return left == right
    if isinstance(op, ast.NotEq):
        return left != right
    if isinstance(op, ast.Lt):
        return left < right
    if isinstance(op, ast.LtE):
        return left <= right
    if isinstance(op, ast.Gt):
        return left > right
    if isinstance(op, ast.GtE):
        return left >= right
    if isinstance(op, ast.In):
        return left in right
    if isinstance(op, ast.NotIn):
        return left not in right
    if isinstance(op, ast.Is):
        return left is right
    if isinstance(op, ast.IsNot):
        return left is not right
    raise ConditionError(f"unsupported comparison operator {type(op).__name__}")


def evaluate_expression(condition: str, state: Mapping[str, Any]) -> str:
    """Evaluate an expression condition and return ``"true"``/``"false"``."""
    tree = compile_expression(condition)
    return EXPRESSION_TRUE if _eval_node(tree, state) else EXPRESSION_FALSE


# ---------------------------------------------------------------------------
# Unified evaluation
# ---------------------------------------------------------------------------
def evaluate_condition(
    condition: str,
    state: Mapping[str, Any],
    registry: Optional[PredicateRegistry] = None,
) -> str:
    """Evaluate ``condition`` against ``state`` and return a route key."""
    kind = classify_condition(condition)
    if kind.kind == "predicate":
        if registry is None or not registry.has(kind.value):
            registered = list(registry.names()) if registry else []
            raise ConditionError(
                f"Unknown predicate {kind.value!r}. Registered predicates: {registered}"
            )
        return registry.evaluate(kind.value, state)
    return evaluate_expression(kind.value, state)


def validate_condition(
    condition: str,
    registry: Optional[PredicateRegistry] = None,
) -> ConditionKind:
    """Validate a condition string without evaluating it.

    Raises :class:`ConditionError` for malformed expressions or unknown
    predicate references.
    """
    kind = classify_condition(condition)
    if kind.kind == "predicate":
        if registry is None or not registry.has(kind.value):
            registered = list(registry.names()) if registry else []
            raise ConditionError(
                f"Unknown predicate {kind.value!r}. Registered predicates: {registered}"
            )
    else:
        compile_expression(kind.value)
    return kind


# ---------------------------------------------------------------------------
# Default predicate registry mirroring the current orchestrator routing
# ---------------------------------------------------------------------------
def _review_approved(state: Mapping[str, Any]) -> str:
    return "approved" if state.get("review_status") == "APPROVED" else "not_approved"


def _review_rejected(state: Mapping[str, Any]) -> str:
    return "rejected" if state.get("review_status") == "REJECTED" else "not_rejected"


def _review_blocked(state: Mapping[str, Any]) -> str:
    return "blocked" if state.get("review_status") == "BLOCKED" else "not_blocked"


def _has_current_task(state: Mapping[str, Any]) -> str:
    return "has_task" if state.get("current_task_id") else "no_task"


def _plan_exhausted(state: Mapping[str, Any]) -> str:
    status = state.get("review_status")
    if not state.get("current_task_id") or status in ("COMPLETED", "STALLED"):
        return "exhausted"
    return "has_task"


def _groomer_approved(state: Mapping[str, Any]) -> str:
    return "approved" if state.get("groomer_approved", False) else "rejected"


def _review_outcome(state: Mapping[str, Any]) -> str:
    """Mirror ``should_continue_reviewer()``: APPROVED/REJECTED/BLOCKED."""
    status = state.get("review_status", "")
    if status == "APPROVED":
        return "approved"
    if status == "REJECTED":
        return "rejected"
    return "blocked"


def default_predicate_registry() -> PredicateRegistry:
    """Return a registry pre-populated with the orchestrator's routing predicates."""
    registry = PredicateRegistry()
    registry.register_many(
        {
            "review_approved": _review_approved,
            "review_rejected": _review_rejected,
            "review_blocked": _review_blocked,
            "review_outcome": _review_outcome,
            "has_current_task": _has_current_task,
            "plan_exhausted": _plan_exhausted,
            "groomer_approved": _groomer_approved,
        }
    )
    return registry
