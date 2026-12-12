"""YAML DAG schema for the agentic orchestrator pipeline.

This package defines the *canonical* pipeline format: a YAML document that
describes graph metadata, a schema version, an entrypoint, nodes (generic
verbs or custom nodes), edges, conditional transitions, terminal states, node
arguments / context injection, retry / timeout metadata, and an optional UI
``layout`` block that is kept separate from execution metadata.

Quick start
-----------
.. code-block:: python

    from dag_schema import load_dag, load_dag_with_layout

    dag = load_dag("pipelines/orchestrator.yaml")
    print(dag.entrypoint, dag.node_ids())

    dag, layout = load_dag_with_layout("pipelines/orchestrator.yaml")
    print(layout.nodes["planner"].x)

Modules
-------
``types``       normalized dataclasses (``Dag``, ``Node``, ``Edge``, ...)
``verbs``       built-in verb catalogue + custom node contract
``conditions``  named predicate registry + safe expression conditions
``routing``     small explicit routing API (``route``/``resolve_route``/``RoutingTable``)
``validator``   structural validation of raw YAML documents
``loader``      YAML -> normalized ``Dag``
``layout``      UI layout metadata (never mixed into execution metadata)
``ui``          frontend-editable JSON contract (execution + layout blocks)
``ui_validation`` backend validation rules for the frontend save format
``ui_verbs``    minimal control-flow verb surface derived from the pipeline
``context``     extra-context injection (``soul.md``, ``skills.md``, ...)
``contract``    node model + execution contract (handlers, registry)
``handlers``    built-in verb handler implementations
``custom_nodes`` custom node registry + orchestrator custom node specs
``compiler``    compile a ``Dag`` into a LangGraph ``StateGraph``
"""

from __future__ import annotations

from .compiler import (
    CHECKPOINTER_MODES,
    INTERACTIVE_SERVICE,
    CompiledGraph,
    CompilerError,
    DagCompiler,
    compile_dag,
    compile_orchestrator_graph,
)
from .conditions import (
    ConditionError,
    ConditionKind,
    PredicateRegistry,
    classify_condition,
    compile_expression,
    default_predicate_registry,
    evaluate_condition,
    evaluate_expression,
    validate_condition,
)
from .context import (
    DEFAULT_CONTEXT_ROLE,
    SYSTEM_ROLES,
    USER_ROLES,
    ContextResolutionError,
    NodeContext,
    ResolvedContext,
    resolve_context,
    resolve_node_context,
)
from .contract import (
    ContractError,
    ExecutionContract,
    NodeContract,
    NodeExecutionError,
    NodeHandler,
    NodeInvocation,
    NodeResult,
    VerbHandlerRegistry,
    build_default_contract,
)
from .custom_nodes import (
    ORCHESTRATOR_CUSTOM_NODES,
    custom_node_rationale,
    load_callable,
    orchestrator_custom_nodes,
    register_custom_node,
)
from .handlers import BUILTIN_HANDLERS, builtin_handlers
from .layout import (
    EdgeLayout,
    GroupLayout,
    Layout,
    NodeLayout,
    Viewport,
    extract_layout,
    layout_for_dag,
    merge_layout,
    strip_layout,
)
from .loader import (
    DagLoadError,
    build_dag,
    load_dag,
    load_dag_with_layout,
    parse_yaml,
    read_yaml,
)
from .routing import (
    ROUTING_VERBS,
    RoutingError,
    RoutingRule,
    RoutingTable,
    build_routing_table,
    resolve_route,
    route,
)
from .types import (
    END,
    SCHEMA_VERSION,
    START,
    SUPPORTED_SCHEMA_VERSIONS,
    ConditionalTransition,
    ContextInjection,
    Dag,
    Edge,
    GraphMetadata,
    Node,
    RetryPolicy,
    TimeoutPolicy,
)
from .ui import (
    EDGE_LABEL_POSITIONS,
    EDGE_STYLES,
    UI_DOCUMENT_KEYS,
    UI_EXECUTION_KEYS,
    UI_SCHEMA_VERSION,
    UiContractError,
    UiDocument,
    UiEdge,
    UiNode,
    build_ui_document,
    parse_ui_document,
    ui_document_from_dag,
    ui_document_to_yaml_doc,
)
from .ui_validation import (
    UiValidationError,
    UiValidationResult,
    load_ui_document,
    validate_ui_document,
)
from .ui_verbs import (
    CONTROL_VERBS,
    CONTROL_VERB_DESCRIPTIONS,
    PAUSE_VERBS,
    ControlVerbReport,
    ControlVerbUsage,
    control_verb_catalogue,
    derive_control_verbs,
    is_control_verb,
    validate_control_verbs,
)
from .validator import (
    DagValidationError,
    ValidationIssue,
    ValidationResult,
    find_cycles,
    reachable_nodes,
    validate_dag_document,
)
from .verbs import (
    CustomNodeSpec,
    VerbSpec,
    get_verb_spec,
    is_supported_verb,
    list_verbs,
    validate_verb_args,
    verb_catalogue,
)

__all__ = [
    # compiler
    "CHECKPOINTER_MODES",
    "INTERACTIVE_SERVICE",
    "CompiledGraph",
    "CompilerError",
    "DagCompiler",
    "compile_dag",
    "compile_orchestrator_graph",
    # types
    "END",
    "START",
    "SCHEMA_VERSION",
    "SUPPORTED_SCHEMA_VERSIONS",
    "ConditionalTransition",
    "ContextInjection",
    "Dag",
    "Edge",
    "GraphMetadata",
    "Node",
    "RetryPolicy",
    "TimeoutPolicy",
    # verbs
    "CustomNodeSpec",
    "VerbSpec",
    "get_verb_spec",
    "is_supported_verb",
    "list_verbs",
    "validate_verb_args",
    "verb_catalogue",
    # context
    "DEFAULT_CONTEXT_ROLE",
    "SYSTEM_ROLES",
    "USER_ROLES",
    "ContextResolutionError",
    "NodeContext",
    "ResolvedContext",
    "resolve_context",
    "resolve_node_context",
    # contract
    "ContractError",
    "ExecutionContract",
    "NodeContract",
    "NodeExecutionError",
    "NodeHandler",
    "NodeInvocation",
    "NodeResult",
    "VerbHandlerRegistry",
    "build_default_contract",
    # handlers
    "BUILTIN_HANDLERS",
    "builtin_handlers",
    # custom nodes
    "ORCHESTRATOR_CUSTOM_NODES",
    "custom_node_rationale",
    "load_callable",
    "orchestrator_custom_nodes",
    "register_custom_node",
    # conditions
    "ConditionError",
    "ConditionKind",
    "PredicateRegistry",
    "classify_condition",
    "compile_expression",
    "default_predicate_registry",
    "evaluate_condition",
    "evaluate_expression",
    "validate_condition",
    # routing
    "ROUTING_VERBS",
    "RoutingError",
    "RoutingRule",
    "RoutingTable",
    "build_routing_table",
    "resolve_route",
    "route",
    # validator
    "DagValidationError",
    "ValidationIssue",
    "ValidationResult",
    "find_cycles",
    "reachable_nodes",
    "validate_dag_document",
    # loader
    "DagLoadError",
    "build_dag",
    "load_dag",
    "load_dag_with_layout",
    "parse_yaml",
    "read_yaml",
    # layout
    "EdgeLayout",
    "GroupLayout",
    "Layout",
    "NodeLayout",
    "Viewport",
    "extract_layout",
    "layout_for_dag",
    "merge_layout",
    "strip_layout",
    # ui contract
    "EDGE_LABEL_POSITIONS",
    "EDGE_STYLES",
    "UI_DOCUMENT_KEYS",
    "UI_EXECUTION_KEYS",
    "UI_SCHEMA_VERSION",
    "UiContractError",
    "UiDocument",
    "UiEdge",
    "UiNode",
    "build_ui_document",
    "parse_ui_document",
    "ui_document_from_dag",
    "ui_document_to_yaml_doc",
    # ui validation (frontend save format)
    "UiValidationError",
    "UiValidationResult",
    "load_ui_document",
    "validate_ui_document",
    # ui control verbs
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
