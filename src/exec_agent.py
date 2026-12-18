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
from langchain_core.tools import BaseTool  # noqa: E402

from logger.loki import build_loki_telemetry  # noqa: E402
from logger.telemetry import (  # noqa: E402
    TelemetryLogger,
    model_identity,
)
from model_factory import (  # noqa: E402
    EXEC_AGENT_MODEL_CONFIG,
    ModelFactory,
)
from pipelines.base import (  # noqa: E402
    load_role_prompt,
    message_text,
)
from tool_loop import (  # noqa: E402
    run_tool_loop,
)
from tools.role_tools import resolve_role_tools  # noqa: E402

ROLES_DIR = _SRC_DIR / "roles"

EXEC_MODEL_FACTORY = ModelFactory(EXEC_AGENT_MODEL_CONFIG)
DEFAULT_PROVIDER_ENV = EXEC_AGENT_MODEL_CONFIG.provider_env
DEFAULT_MODEL_ENV = EXEC_AGENT_MODEL_CONFIG.model_env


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


def _bind_tools(model: Any, tools: Sequence[BaseTool]) -> Any:
    """Bind ``tools`` to ``model`` when it supports tool calling."""
    if not tools:
        return model
    bind = getattr(model, "bind_tools", None)
    if not callable(bind):
        return model
    try:
        return bind(tools)
    except NotImplementedError:
        return model


def run_role(
    role: str,
    prompt: str,
    *,
    model: Optional[Any] = None,
    model_factory: Optional[ModelFactory] = None,
    provider: Optional[str] = None,
    model_name: Optional[str] = None,
    telemetry: Optional[TelemetryLogger] = None,
    tools: Optional[Sequence[BaseTool]] = None,
    store: Optional[Any] = None,
    max_tool_rounds: int = 25,
) -> str:
    """Invoke a role prompt against a chat model and return the reply text.

    The role's tool set is resolved from its ``agents.md`` contract unless
    ``tools`` is passed explicitly. Roles whose prompts forbid tool use get an
    empty tool set and behave like a single-shot completion.
    """
    role_path = resolve_role_path(role)
    system_prompt = load_role_prompt_from_path(role_path)
    agent_label = role_path.name.removesuffix(".agents.md") or "exec_agent"
    resolved_telemetry = telemetry or build_loki_telemetry(
        default_agent=agent_label,
        default_stream="exec_agent",
    )
    resolved_tools = (
        list(tools)
        if tools is not None
        else resolve_role_tools(agent_label, store=store)
    )
    if model is None:
        factory = model_factory or EXEC_MODEL_FACTORY
        model = factory.create(provider=provider, model=model_name)
    resolved_model_name = model_name or model_identity(model)
    model = _bind_tools(model, resolved_tools)
    instrumented = resolved_telemetry.wrap_model(
        model, agent=agent_label, stream="exec_agent"
    )
    messages = [
        SystemMessage(content=system_prompt),
        HumanMessage(content=prompt),
    ]
    resolved_telemetry.log(
        "agent_start",
        agent=agent_label,
        stream="exec_agent",
        entrypoint="exec_agent",
        role=str(role_path.name),
        provider=provider,
        model=resolved_model_name,
        tools=[tool.name for tool in resolved_tools],
        prompt=prompt[:2000],
    )

    def _log_tool_call(name: str, args: dict, result: Any) -> None:
        resolved_telemetry.log(
            "tool_call",
            agent=agent_label,
            stream="exec_agent",
            entrypoint="exec_agent",
            role=str(role_path.name),
            tool=name,
            args=args,
            result=str(result)[:1000],
        )

    response = run_tool_loop(
        instrumented,
        messages,
        tools=resolved_tools,
        max_rounds=max_tool_rounds,
        on_tool_call=_log_tool_call,
    )
    reply = message_text(response)
    resolved_telemetry.log(
        "agent_complete",
        agent=agent_label,
        stream="exec_agent",
        entrypoint="exec_agent",
        role=str(role_path.name),
        model=resolved_model_name,
        reply=reply[:2000],
    )
    return reply


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    stdin: Optional[Any] = None,
    stdout: Optional[Any] = None,
    model: Optional[Any] = None,
    telemetry: Optional[TelemetryLogger] = None,
    loki_url: Optional[str] = None,
    store: Optional[Any] = None,
    tools: Optional[Sequence[BaseTool]] = None,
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
    parser.add_argument("--loki-url", dest="loki_url", default=None)
    args = parser.parse_args(list(argv) if argv is not None else None)
    resolved_loki_url = loki_url or args.loki_url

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

    resolved_telemetry = telemetry or build_loki_telemetry(
        loki_url=resolved_loki_url,
        default_stream="exec_agent",
    )
    try:
        reply = run_role(
            args.role,
            prompt,
            model=model,
            provider=args.provider,
            model_name=args.model_name,
            telemetry=resolved_telemetry,
            tools=tools,
            store=store,
        )
    except Exception as exc:  # noqa: BLE001 - surface as a plain error line
        resolved_telemetry.log(
            "agent_error",
            agent=str(args.role),
            stream="exec_agent",
            entrypoint="exec_agent",
            level="error",
            error=str(exc),
        )
        stdout.write(f"agent execution failed: {exc}\n")
        stdout.flush()
        return 1

    stdout.write(reply if reply.endswith("\n") else reply + "\n")
    stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
