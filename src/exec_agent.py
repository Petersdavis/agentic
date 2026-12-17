"""Generic role-driven execution entrypoint.

This is the single canonical command shape used by every agent role file::

    pdm run -- src/exec_agent.py <role-file> "<prompt>"

The prompt can also be provided on ``stdin`` so that multiline prompts work
with shell heredocs::

    pdm run -- src/exec_agent.py task_manager.agents.md <<'EOF'
    add the following task to the db: {...}
    EOF

The role file is resolved relative to ``src/roles`` when only a filename is
given, or used as-is when it is an existing path.

The runner is deliberately thin: it loads the role prompt, invokes a chat
model once, and prints the plain-text reply to ``stdout``. Nothing is
hard-coded to a specific agent, so roles stay pure prompt contracts.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Optional, Sequence

_SRC_DIR = Path(__file__).resolve().parent
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from langchain_core.messages import HumanMessage, SystemMessage  # noqa: E402

from pipelines.base import (  # noqa: E402
    create_pipeline_model,
    load_role_prompt,
    message_text,
    resolve_model_settings,
)

ROLES_DIR = _SRC_DIR / "roles"

DEFAULT_PROVIDER_ENV: tuple[str, ...] = (
    "ROLE_ORCHESTRATOR_PROVIDER",
    "ROLE_PLANNER_PROVIDER",
)
DEFAULT_MODEL_ENV: tuple[str, ...] = (
    "ROLE_ORCHESTRATOR_MODEL",
    "ROLE_PLANNER_MODEL",
)


def resolve_role_path(role: str) -> Path:
    """Resolve a role argument to an existing ``.agents.md`` file path."""
    candidate = Path(role)
    if candidate.is_file():
        return candidate
    if not candidate.is_absolute():
        in_roles = ROLES_DIR / role
        if in_roles.is_file():
            return in_roles
    raise FileNotFoundError(f"Role file not found: {role!r}")


def load_role_prompt_from_path(path: Path) -> str:
    """Read and strip a role prompt file."""
    return path.read_text(encoding="utf-8").strip()


def run_role(
    role: str,
    prompt: str,
    *,
    model: Optional[Any] = None,
    provider: Optional[str] = None,
    model_name: Optional[str] = None,
) -> str:
    """Invoke a role prompt against a chat model and return the reply text."""
    system_prompt = load_role_prompt_from_path(resolve_role_path(role))
    if model is None:
        resolved_provider, resolved_model = resolve_model_settings(
            provider, model_name,
            provider_env=DEFAULT_PROVIDER_ENV,
            model_env=DEFAULT_MODEL_ENV,
        )
        model = create_pipeline_model(
            provider=resolved_provider,
            model=resolved_model,
            provider_env=DEFAULT_PROVIDER_ENV,
            model_env=DEFAULT_MODEL_ENV,
        )
    response = model.invoke(
        [
            SystemMessage(content=system_prompt),
            HumanMessage(content=prompt),
        ]
    )
    return message_text(response)


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    stdin: Optional[Any] = None,
    stdout: Optional[Any] = None,
    model: Optional[Any] = None,
) -> int:
    """CLI entrypoint for generic role execution."""
    parser = argparse.ArgumentParser(
        description="Execute a role prompt with the configured chat model."
    )
    parser.add_argument("role", help="Role file name or path")
    parser.add_argument(
        "prompt",
        nargs="?",
        default=None,
        help="Prompt text. Reads from stdin when omitted or '-'.",
    )
    parser.add_argument("--provider", default=None)
    parser.add_argument("--model", dest="model_name", default=None)
    args = parser.parse_args(list(argv) if argv is not None else None)

    stdin = stdin if stdin is not None else sys.stdin
    stdout = stdout if stdout is not None else sys.stdout

    prompt = args.prompt
    if prompt is None or prompt == "-":
        prompt = stdin.read()
    prompt = prompt.strip()

    if not prompt:
        stdout.write("no prompt provided\n")
        stdout.flush()
        return 1

    try:
        reply = run_role(
            args.role,
            prompt,
            model=model,
            provider=args.provider,
            model_name=args.model_name,
        )
    except Exception as exc:  # noqa: BLE001 - surface as a plain error line
        stdout.write(f"agent execution failed: {exc}\n")
        stdout.flush()
        return 1

    stdout.write(reply if reply.endswith("\n") else reply + "\n")
    stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
