"""Node model and execution contract for the YAML DAG runtime.

This module turns the *declarative* node definitions from
:mod:`dag_schema.types` into an *executable* contract:

* :class:`NodeContract` — the resolved, validated contract for one node: its
  verb (or custom implementation), arguments, declared inputs/outputs and
  resolved extra-context bundle.
* :class:`NodeInvocation` — everything a handler receives at call time
  (node id, verb, args, state, resolved context, services).
* :class:`NodeResult` — the normalized return value of a handler: a state
  update mapping plus optional route key / logs.
* :class:`VerbHandlerRegistry` — maps a built-in verb name to a handler.
* :class:`ExecutionContract` — the runtime registry that resolves a
  :class:`~dag_schema.types.Node` to a handler, validates its contract and
  executes it.

Design rules
------------
1. **Handlers are uniform.**  Every handler — generic verb or custom node —
   has the signature ``handler(invocation: NodeInvocation) -> NodeResult``.
   That is the whole execution contract.
2. **Verbs are a small closed set.**  The runtime understands the verbs in
   :mod:`dag_schema.verbs`; anything else must be registered as a custom node.
3. **Context is injected, not hard-coded.**  ``soul.md``, ``skills.md``, role
   prompts, free-form text blocks and state slices all arrive through
   :class:`~dag_schema.context.NodeContext`.
4. **Contracts are testable.**  :meth:`NodeContract.validate` reports missing
   required args and unknown args without executing anything.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple, Union

from .context import NodeContext, resolve_context
from .types import Dag, Node
from .verbs import (
    CustomNodeSpec,
    get_verb_spec,
    is_supported_verb,
    list_verbs,
    validate_verb_args,
)

PathLike = Union[str, Path]

#: Signature every node handler must implement.
NodeHandler = Callable[["NodeInvocation"], "NodeResult"]


class ContractError(ValueError):
    """Raised when a node cannot be resolved to a valid execution contract."""


class NodeExecutionError(RuntimeError):
    """Raised when a node handler fails during execution."""


@dataclass(frozen=True)
class NodeResult:
    """Normalized result of executing a node handler.

    ``update`` is merged into the runtime state (LangGraph semantics: only the
    returned keys are written).  ``route`` is an optional route key used by
    conditional transitions.  ``logs`` are appended to ``state["logs"]``.
    """

    update: Dict[str, Any] = field(default_factory=dict)
    route: Optional[str] = None
    logs: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {"update": dict(self.update), "route": self.route, "logs": list(self.logs)}


@dataclass(frozen=True)
class NodeInvocation:
    """Everything a node handler receives at call time."""

    node_id: str
    verb: Optional[str]
    args: Mapping[str, Any]
    state: Mapping[str, Any]
    context: NodeContext
    services: Mapping[str, Any] = field(default_factory=dict)
    custom: Optional[str] = None

    def arg(self, name: str, default: Any = None) -> Any:
        """Return an argument value with a default."""
        return self.args.get(name, default)

    def state_value(self, key: str, default: Any = None) -> Any:
        """Return a state value with a default."""
        return self.state.get(key, default)

    def service(self, name: str, default: Any = None) -> Any:
        """Return an injected runtime service (memory, store, telemetry, ...)."""
        return self.services.get(name, default)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "node_id": self.node_id,
            "verb": self.verb,
            "custom": self.custom,
            "args": dict(self.args),
            "context": self.context.to_dict(),
            "services": sorted(self.services),
        }


@dataclass(frozen=True)
class NodeContract:
    """The resolved execution contract for a single node."""

    node_id: str
    kind: str  # "generic" | "custom"
    verb: Optional[str] = None
    custom: Optional[str] = None
    args: Mapping[str, Any] = field(default_factory=dict)
    inputs: Tuple[str, ...] = ()
    outputs: Tuple[str, ...] = ()
    required_args: Tuple[str, ...] = ()
    optional_args: Mapping[str, Any] = field(default_factory=dict)
    context_roles: Tuple[str, ...] = ()
    handler: Optional[NodeHandler] = None

    def validate(self) -> Tuple[str, ...]:
        """Return human-readable contract problems (empty tuple == valid).

        Checks performed:

        * a handler is attached;
        * generic nodes name a supported verb and their ``args`` match the
          verb contract (required present, no unknown keys);
        * custom nodes name a registered custom implementation;
        * every declared ``context_roles`` label is a non-empty string.
        """
        problems: List[str] = []
        if self.handler is None:
            problems.append(f"node {self.node_id!r} has no handler attached")
        if self.kind == "generic":
            if not self.verb:
                problems.append(f"node {self.node_id!r} is generic but declares no verb")
            elif not is_supported_verb(self.verb):
                problems.append(
                    f"node {self.node_id!r} uses unknown verb {self.verb!r}; "
                    f"supported verbs: {list(list_verbs())}"
                )
            else:
                problems.extend(
                    f"node {self.node_id!r}: {problem}"
                    for problem in validate_verb_args(self.verb, self.args)
                )
        elif self.kind == "custom":
            if not self.custom:
                problems.append(f"node {self.node_id!r} is custom but declares no name")
        else:
            problems.append(f"node {self.node_id!r} has unknown kind {self.kind!r}")
        for role in self.context_roles:
            if not isinstance(role, str) or not role.strip():
                problems.append(f"node {self.node_id!r} has an empty context role")
        return tuple(problems)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "node_id": self.node_id,
            "kind": self.kind,
            "verb": self.verb,
            "custom": self.custom,
            "args": dict(self.args),
            "inputs": list(self.inputs),
            "outputs": list(self.outputs),
            "required_args": list(self.required_args),
            "optional_args": dict(self.optional_args),
            "context_roles": list(self.context_roles),
        }


class VerbHandlerRegistry:
    """Maps built-in verb names to their handlers."""

    def __init__(self, handlers: Optional[Mapping[str, NodeHandler]] = None) -> None:
        self._handlers: Dict[str, NodeHandler] = dict(handlers or {})

    def register(self, verb: str, handler: NodeHandler) -> None:
        """Register ``handler`` for ``verb`` (must be a supported verb)."""
        if not is_supported_verb(verb):
            raise ContractError(
                f"cannot register handler for unknown verb {verb!r}; "
                f"supported verbs: {list(list_verbs())}"
            )
        if not callable(handler):
            raise ContractError(f"handler for verb {verb!r} is not callable")
        self._handlers[verb] = handler

    def has(self, verb: str) -> bool:
        return verb in self._handlers

    def get(self, verb: str) -> NodeHandler:
        """Return the handler for ``verb`` or raise :class:`ContractError`."""
        try:
            return self._handlers[verb]
        except KeyError:
            raise ContractError(
                f"no handler registered for verb {verb!r}; "
                f"registered verbs: {list(self.verbs())}"
            ) from None

    def verbs(self) -> Tuple[str, ...]:
        return tuple(sorted(self._handlers))

    def missing_verbs(self) -> Tuple[str, ...]:
        """Return supported verbs that have no registered handler."""
        return tuple(v for v in list_verbs() if v not in self._handlers)


class ExecutionContract:
    """Runtime registry resolving nodes to handlers and executing them."""

    def __init__(
        self,
        *,
        verb_handlers: Optional[VerbHandlerRegistry] = None,
        custom_nodes: Optional[Mapping[str, CustomNodeSpec]] = None,
        services: Optional[Mapping[str, Any]] = None,
        repo_root: Optional[PathLike] = None,
    ) -> None:
        self.verb_handlers = verb_handlers or VerbHandlerRegistry()
        self.custom_nodes: Dict[str, CustomNodeSpec] = dict(custom_nodes or {})
        self._custom_handlers: Dict[str, NodeHandler] = {}
        self.services: Dict[str, Any] = dict(services or {})
        self.repo_root = Path(repo_root).resolve() if repo_root else None

    # -- registration ----------------------------------------------------
    def register_custom_node(
        self,
        spec: CustomNodeSpec,
        handler: Optional[NodeHandler] = None,
    ) -> None:
        """Register a custom node implementation.

        ``handler`` may be omitted when ``spec.callable_path`` is a dotted
        ``module:attr`` path; it is then imported lazily on first execution.
        """
        if not isinstance(spec, CustomNodeSpec):
            raise ContractError(
                f"expected a CustomNodeSpec, got {type(spec).__name__}"
            )
        if not spec.name:
            raise ContractError("custom node spec must have a name")
        if handler is not None and not callable(handler):
            raise ContractError(f"handler for custom node {spec.name!r} is not callable")
        self.custom_nodes[spec.name] = spec
        if handler is not None:
            self._custom_handlers[spec.name] = handler

    def register_custom_handler(self, name: str, handler: NodeHandler) -> None:
        """Register a handler for an already-declared custom node name."""
        if name not in self.custom_nodes:
            raise ContractError(
                f"cannot register handler for undeclared custom node {name!r}; "
                f"declared: {sorted(self.custom_nodes)}"
            )
        if not callable(handler):
            raise ContractError(f"handler for custom node {name!r} is not callable")
        self._custom_handlers[name] = handler

    def register_service(self, name: str, value: Any) -> None:
        """Inject a runtime service available to every handler."""
        self.services[name] = value

    # -- resolution ------------------------------------------------------
    def _custom_handler(self, name: str) -> NodeHandler:
        handler = self._custom_handlers.get(name)
        if handler is not None:
            return handler
        spec = self.custom_nodes.get(name)
        if spec is None:
            raise ContractError(
                f"unknown custom node {name!r}; registered: {sorted(self.custom_nodes)}"
            )
        if not spec.callable_path:
            raise ContractError(
                f"custom node {name!r} has no handler and no callable_path"
            )
        from .custom_nodes import load_callable

        handler = load_callable(spec.callable_path)
        self._custom_handlers[name] = handler
        return handler

    def contract_for(self, node: Node) -> NodeContract:
        """Resolve ``node`` to a :class:`NodeContract` (raises on problems)."""
        context_roles = tuple(
            (entry.role or "context") for entry in (node.context or ())
        )
        if node.is_custom:
            name = str(node.custom)
            spec = self.custom_nodes.get(name)
            if spec is None:
                raise ContractError(
                    f"node {node.id!r} references unknown custom node {name!r}; "
                    f"registered: {sorted(self.custom_nodes)}"
                )
            contract = NodeContract(
                node_id=node.id,
                kind="custom",
                custom=name,
                args=dict(node.args),
                inputs=tuple(spec.inputs),
                outputs=tuple(spec.outputs),
                required_args=tuple(spec.required_args),
                optional_args={},
                context_roles=context_roles,
                handler=self._custom_handler(name),
            )
        else:
            verb = str(node.verb)
            if not is_supported_verb(verb):
                raise ContractError(
                    f"node {node.id!r} uses unknown verb {verb!r}; "
                    f"supported verbs: {list(list_verbs())}"
                )
            spec = get_verb_spec(verb)
            contract = NodeContract(
                node_id=node.id,
                kind="generic",
                verb=verb,
                args=dict(node.args),
                inputs=tuple(spec.inputs),
                outputs=tuple(spec.outputs),
                required_args=tuple(spec.required_args),
                optional_args=dict(spec.optional_args),
                context_roles=context_roles,
                handler=self.verb_handlers.get(verb),
            )
        problems = contract.validate()
        if problems:
            raise ContractError(
                f"invalid contract for node {node.id!r}: " + "; ".join(problems)
            )
        return contract

    def contracts_for(self, dag: Dag) -> Tuple[NodeContract, ...]:
        """Resolve every node in ``dag``."""
        return tuple(self.contract_for(node) for node in dag.nodes)

    def validate_dag(self, dag: Dag) -> Tuple[str, ...]:
        """Return contract problems for every node in ``dag``."""
        problems: List[str] = []
        for node in dag.nodes:
            try:
                self.contract_for(node)
            except ContractError as exc:
                problems.append(str(exc))
        return tuple(problems)

    # -- execution -------------------------------------------------------
    def execute(
        self,
        node: Node,
        state: Mapping[str, Any],
        *,
        services: Optional[Mapping[str, Any]] = None,
    ) -> NodeResult:
        """Resolve, validate and execute ``node`` against ``state``."""
        contract = self.contract_for(node)
        merged_services: Dict[str, Any] = dict(self.services)
        if services:
            merged_services.update(services)
        context = resolve_context(
            node.context or (),
            state,
            repo_root=self.repo_root,
            blobs=merged_services.get("context_blobs"),
        )
        invocation = NodeInvocation(
            node_id=node.id,
            verb=contract.verb,
            custom=contract.custom,
            args=dict(node.args),
            state=state,
            context=context,
            services=merged_services,
        )
        assert contract.handler is not None  # guaranteed by contract_for
        try:
            result = contract.handler(invocation)
        except Exception as exc:  # noqa: BLE001 - wrap for actionable context
            raise NodeExecutionError(
                f"node {node.id!r} ({contract.kind} {contract.verb or contract.custom!r}) "
                f"failed: {exc}"
            ) from exc
        return _coerce_result(node.id, result)

    def as_node_function(
        self,
        node: Node,
        *,
        services: Optional[Mapping[str, Any]] = None,
    ) -> Callable[[Mapping[str, Any]], Dict[str, Any]]:
        """Adapt ``node`` to a LangGraph-compatible ``state -> update`` callable."""

        def _node_fn(state: Mapping[str, Any]) -> Dict[str, Any]:
            result = self.execute(node, state, services=services)
            update = dict(result.update)
            if result.logs:
                existing = list(state.get("logs") or [])
                update["logs"] = existing + list(result.logs)
            return update

        _node_fn.__name__ = f"node_{node.id}"
        return _node_fn


def _coerce_result(node_id: str, result: Any) -> NodeResult:
    """Normalize a handler return value into a :class:`NodeResult`.

    Handlers may return a :class:`NodeResult`, a plain state-update mapping, or
    ``None`` (treated as an empty update).
    """
    if isinstance(result, NodeResult):
        return result
    if result is None:
        return NodeResult()
    if isinstance(result, Mapping):
        return NodeResult(update=dict(result))
    raise NodeExecutionError(
        f"node {node_id!r} handler returned {type(result).__name__}; "
        "expected NodeResult, a mapping, or None"
    )


def build_default_contract(
    *,
    services: Optional[Mapping[str, Any]] = None,
    repo_root: Optional[PathLike] = None,
    custom_nodes: Optional[Mapping[str, CustomNodeSpec]] = None,
) -> ExecutionContract:
    """Build an :class:`ExecutionContract` with all built-in verb handlers.

    ``custom_nodes`` defaults to the orchestrator's custom node specs (see
    :mod:`dag_schema.custom_nodes`).  Pass an explicit mapping to override.
    """
    from .custom_nodes import orchestrator_custom_nodes
    from .handlers import builtin_handlers

    registry = VerbHandlerRegistry(builtin_handlers())
    specs = dict(custom_nodes) if custom_nodes is not None else orchestrator_custom_nodes()
    return ExecutionContract(
        verb_handlers=registry,
        custom_nodes=specs,
        services=services,
        repo_root=repo_root,
    )


__all__ = [
    "ContractError",
    "ExecutionContract",
    "NodeContract",
    "NodeExecutionError",
    "NodeHandler",
    "NodeInvocation",
    "NodeResult",
    "VerbHandlerRegistry",
    "build_default_contract",
]
