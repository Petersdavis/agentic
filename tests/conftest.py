import sys
from pathlib import Path
import pytest

# Add .shared_orchestrator to sys.path for test discovery
orchestrator_path = str(Path(__file__).resolve().parent.parent / ".shared_orchestrator")
if orchestrator_path not in sys.path:
    sys.path.insert(0, orchestrator_path)


@pytest.fixture(autouse=True)
def disable_external_api_calls_in_tests(request, monkeypatch):
    """Ensure unit tests do not make unexpected external network API calls."""
    if "test_config" in str(request.node.fspath) or "test_models" in str(request.node.fspath):
        return
    monkeypatch.setattr("config.config.validate_keys", lambda roles: {r: False for r in roles})


# ---------------------------------------------------------------------------
# YAML DAG schema fixtures
# ---------------------------------------------------------------------------
from dag_schema import default_predicate_registry  # noqa: E402
from dag_schema.verbs import CustomNodeSpec  # noqa: E402


@pytest.fixture
def registry():
    """Default predicate registry (mirrors the orchestrator routing helpers)."""
    return default_predicate_registry()


@pytest.fixture
def custom_nodes():
    """Custom node specs used by the sample orchestrator pipeline.

    Only ``groomer`` and ``planner`` are custom; ``memory_agent`` is the
    generic ``llm_prompt`` verb since the migration cleanup phase.
    """
    return {
        name: CustomNodeSpec(
            name=name,
            callable_path=f"nodes.{name}:{name}_node_exec",
            description=f"custom {name} node",
        )
        for name in ("groomer", "planner")
    }


@pytest.fixture
def minimal_doc():
    """A tiny valid two-node pipeline document."""
    return {
        "schema_version": 1,
        "graph": {"id": "minimal", "name": "Minimal"},
        "entrypoint": "start_node",
        "nodes": [
            {"id": "start_node", "verb": "route"},
            {"id": "finish_node", "verb": "route"},
        ],
        "edges": [{"from": "start_node", "to": "finish_node"}],
        "terminal_states": ["__end__"],
    }
