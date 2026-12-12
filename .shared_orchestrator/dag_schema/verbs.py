"""Built-in node verbs and the custom-node contract for the YAML DAG schema.

A *verb* is the generic, reusable behaviour a node declares.  The runtime
understands a small closed set of verbs; anything else must be expressed as a
*custom* node that names a registered callable.

Verb catalogue (schema version 1)
---------------------------------
``llm_prompt``
    Render a prompt (role prompt + injected context) and call an LLM.
``memory_lookup``
    Retrieve relevant memories for the current task and inject them into state.
``sql_query``
    Run a read/write SQL statement against the orchestrator SQLite store.
``workspace_edit``
    Provision / mutate / commit an ephemeral git worktree (code writing).
``review``
    Inspect the diff + validation output and decide APPROVED/REJECTED/BLOCKED.
``route``
    Pure routing node: no side effects, only evaluates conditions.
``human_review``
    Human-in-the-loop interrupt that pauses the graph for a decision.
``skill_lookup``
    Infer curated skills for the current task and inject them into state.

Every verb receives its prompt material through the node's ``context:`` bundle
(``file`` / ``text`` / ``state_key`` / ``blob`` entries) and its ``args``.  That
is what lets a single generic verb replace several legacy node-specific
functions: the difference between a "coder" node and a "reviewer" node is the
context payload and the args, not the Python code.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Tuple

#: Verb name -> short human description.
VERB_DESCRIPTIONS: Dict[str, str] = {
    "llm_prompt": "Render a prompt (role + injected context) and call an LLM.",
    "memory_lookup": "Retrieve relevant memories for the current task into state.",
    "sql_query": "Execute a SQL statement against the orchestrator SQLite store.",
    "workspace_edit": "Provision/mutate/commit an ephemeral git worktree.",
    "review": "Inspect diff + validation output and decide APPROVED/REJECTED/BLOCKED.",
    "route": "Pure routing node with no side effects.",
    "human_review": "Human-in-the-loop interrupt that pauses for a decision.",
    "skill_lookup": "Infer curated skills for the current task into state.",
}

#: Verb name -> required ``args`` keys.
VERB_REQUIRED_ARGS: Dict[str, Tuple[str, ...]] = {
    "llm_prompt": ("role",),
    "memory_lookup": (),
    "sql_query": ("statement",),
    "workspace_edit": (),
    "review": (),
    "route": (),
    "human_review": (),
    "skill_lookup": (),
}

#: Verb name -> optional ``args`` keys with their default values.
VERB_OPTIONAL_ARGS: Dict[str, Dict[str, Any]] = {
    "llm_prompt": {
        "prompt_template": None,
        "temperature": 0.0,
        "max_tokens": None,
        "output_state_key": None,
        "tools": (),
        "state_inputs": (),
        "curate_memories": False,
        "source_state_key": "validation_output",
        "project": None,
    },
    "memory_lookup": {
        "top_k": 5,
        "min_similarity": 0.75,
        "project": None,
        "output_state_key": "memory_context",
    },
    "sql_query": {
        "mode": "read",
        "params": (),
        "output_state_key": None,
    },
    "workspace_edit": {
        "validation_runner": None,
        "commit_message": None,
        "preserve_on_failure": True,
        "prompt_template": None,
        "state_inputs": (),
    },
    "review": {
        "max_attempts": 3,
        "on_blocked": "preserve_branch",
        "prompt_template": None,
        "state_inputs": (),
    },
    "route": {},
    "human_review": {
        "report_state_key": "grooming_report",
        "approve_state_key": "groomer_approved",
    },
    "skill_lookup": {
        "skills_dir": None,
        "output_state_key": "suggested_skills",
    },
}

#: Verb name -> state keys the verb reads.
VERB_INPUTS: Dict[str, Tuple[str, ...]] = {
    "llm_prompt": ("current_task", "memory_context", "feedback", "validation_output"),
    "memory_lookup": ("current_task",),
    "sql_query": (),
    "workspace_edit": ("current_task_id", "current_task", "workspace_path", "feedback"),
    "review": ("diff", "validation_output", "attempt_count"),
    "route": (),
    "human_review": ("grooming_report",),
    "skill_lookup": ("current_task",),
}

#: Verb name -> state keys the verb writes.
VERB_OUTPUTS: Dict[str, Tuple[str, ...]] = {
    "llm_prompt": ("logs", "memory_curation"),
    "memory_lookup": ("retrieved_memories", "memory_context"),
    "sql_query": ("logs",),
    "workspace_edit": ("diff", "validation_output", "attempt_count"),
    "review": ("review_status", "feedback", "attempt_count"),
    "route": (),
    "human_review": ("groomer_approved", "groomer_feedback"),
    "skill_lookup": ("suggested_skills",),
}

#: Verbs that are allowed to be the graph entrypoint.
ENTRYPOINT_SAFE_VERBS: Tuple[str, ...] = tuple(VERB_DESCRIPTIONS)


@dataclass(frozen=True)
class VerbSpec:
    """Machine-readable contract for a single verb."""

    name: str
    description: str
    required_args: Tuple[str, ...] = ()
    optional_args: Mapping[str, Any] = field(default_factory=dict)
    inputs: Tuple[str, ...] = ()
    outputs: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "required_args": list(self.required_args),
            "optional_args": dict(self.optional_args),
            "inputs": list(self.inputs),
            "outputs": list(self.outputs),
        }


@dataclass(frozen=True)
class CustomNodeSpec:
    """Contract for a custom node registered by the runtime.

    ``name`` is the value used in YAML (``custom: my_node``); ``callable_path``
    is a dotted import path (``"nodes.planner:planner_node_exec"``) or a bare
    registry key resolved by the compiler.
    """

    name: str
    callable_path: str
    description: str = ""
    inputs: Tuple[str, ...] = ()
    outputs: Tuple[str, ...] = ()
    required_args: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "callable_path": self.callable_path,
            "description": self.description,
            "inputs": list(self.inputs),
            "outputs": list(self.outputs),
            "required_args": list(self.required_args),
        }


def list_verbs() -> Tuple[str, ...]:
    """Return the sorted tuple of supported verb names."""
    return tuple(sorted(VERB_DESCRIPTIONS))


def is_supported_verb(name: Any) -> bool:
    """Return True when ``name`` is a built-in verb."""
    return isinstance(name, str) and name in VERB_DESCRIPTIONS


def get_verb_spec(name: str) -> VerbSpec:
    """Return the :class:`VerbSpec` for ``name`` or raise :class:`KeyError`."""
    if name not in VERB_DESCRIPTIONS:
        raise KeyError(f"Unknown verb: {name!r}. Supported verbs: {list_verbs()}")
    return VerbSpec(
        name=name,
        description=VERB_DESCRIPTIONS[name],
        required_args=VERB_REQUIRED_ARGS.get(name, ()),
        optional_args=dict(VERB_OPTIONAL_ARGS.get(name, {})),
        inputs=VERB_INPUTS.get(name, ()),
        outputs=VERB_OUTPUTS.get(name, ()),
    )


def validate_verb_args(name: str, args: Mapping[str, Any]) -> Tuple[str, ...]:
    """Return a tuple of human-readable problems with ``args`` for verb ``name``.

    An empty tuple means the arguments are valid.
    """
    if name not in VERB_DESCRIPTIONS:
        return (f"Unknown verb {name!r}. Supported verbs: {list_verbs()}",)

    problems = []
    required = VERB_REQUIRED_ARGS.get(name, ())
    optional = VERB_OPTIONAL_ARGS.get(name, {})
    for key in required:
        if key not in args or args[key] in (None, ""):
            problems.append(f"verb {name!r} requires arg {key!r}")
    allowed = set(required) | set(optional)
    for key in args:
        if key not in allowed:
            problems.append(
                f"verb {name!r} does not accept arg {key!r} "
                f"(allowed: {sorted(allowed) or 'none'})"
            )
    return tuple(problems)


def verb_catalogue() -> Dict[str, Dict[str, Any]]:
    """Return the full verb catalogue as plain dicts (for docs / UI)."""
    return {name: get_verb_spec(name).to_dict() for name in list_verbs()}
