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
