"""Shared plumbing for MCP layer 1 LangGraph pipelines.

Every pipeline entrypoint in ``src/pipelines`` operates on the same contract:

1. Args: ``--project <id>`` (required), optional ``--provider`` and ``--model``
   overrides.
2. Input: a human-readable prompt read from stdin.
3. Output: a JSON object written to stdout with ``ok``, optional ``error``, and
   ``results``.
4. Exit code: ``0`` when ``ok`` is true, ``1`` otherwise.

This module owns that generic behaviour along with small helpers shared by
pipelines: role prompt loading, model resolution from environment settings,
robust JSON response parsing, and safe output writing.

Pipeline-specific modules should only implement their LangGraph nodes and a
runner with the shape::

    def run_pipeline(prompt: str, project: str, *, model=None) -> dict: ...

and call :func:`run_pipeline_cli` from their ``main()``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

_SRC_DIR = Path(__file__).resolve().parent.parent
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

ROLES_DIR = _SRC_DIR / "roles"

DEFAULT_PROVIDER_ENV: tuple[str, ...] = (
    "ROLE_PLANNER_PROVIDER",
    "ROLE_ORCHESTRATOR_PROVIDER",
)
DEFAULT_MODEL_ENV: tuple[str, ...] = (
    "ROLE_PLANNER_MODEL",
    "ROLE_ORCHESTRATOR_MODEL",
)

PipelineRunner = Callable[..., Dict[str, Any]]

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)


# ----------------------------------------------------------------------
# Role prompts
# ----------------------------------------------------------------------


def load_role_prompt(filename: str) -> str:
    """Read a role prompt from ``src/roles``."""
    path = ROLES_DIR / filename
    return path.read_text(encoding="utf-8").strip()


# ----------------------------------------------------------------------
# Model resolution
# ----------------------------------------------------------------------


def resolve_setting(
    env_keys: Sequence[str], default: Optional[str] = None
) -> Optional[str]:
    """Return the first non-empty environment value for ``env_keys``."""
    for key in env_keys:
        value = os.getenv(key)
        if value is not None and value.strip():
            return value.strip()
    return default


def resolve_model_settings(
    provider: Optional[str] = None,
    model: Optional[str] = None,
    *,
    provider_env: Sequence[str] = DEFAULT_PROVIDER_ENV,
    model_env: Sequence[str] = DEFAULT_MODEL_ENV,
) -> tuple[str, Optional[str]]:
    """Resolve the provider and optional model name for a pipeline run."""
    resolved_provider = (
        provider or resolve_setting(provider_env) or "openai"
    ).strip().lower()
    resolved_model = (model or resolve_setting(model_env) or "").strip() or None
    return resolved_provider, resolved_model


def create_pipeline_model(
    *,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    provider_env: Sequence[str] = DEFAULT_PROVIDER_ENV,
    model_env: Sequence[str] = DEFAULT_MODEL_ENV,
) -> Any:
    """Create the chat model for a pipeline from args or environment settings."""
    from master_agent import create_chat_model

    resolved_provider, resolved_model = resolve_model_settings(
        provider,
        model,
        provider_env=provider_env,
        model_env=model_env,
    )
    return create_chat_model(provider=resolved_provider, model=resolved_model)


# ----------------------------------------------------------------------
# Text and JSON helpers
# ----------------------------------------------------------------------


def message_text(message: Any) -> str:
    """Extract plain text from a chat message content payload."""
    content = getattr(message, "content", message)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text", "")))
        return "".join(parts)
    return str(content)


def _decode_candidate(candidate: str) -> Any:
    candidate = candidate.strip()
    if not candidate:
        return None
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        pass

    starts = [idx for idx in (candidate.find("["), candidate.find("{")) if idx != -1]
    if not starts:
        return None
    start = min(starts)
    try:
        parsed, _ = json.JSONDecoder().raw_decode(candidate[start:])
        return parsed
    except json.JSONDecodeError:
        return None


def parse_json_response(text: str, expected_type: type) -> Any:
    """Parse a JSON payload from an LLM response.

    Handles fenced code blocks, raw JSON, JSON embedded in prose, and trailing
    text after the JSON value.
    """
    text = (text or "").strip()
    if not text:
        raise ValueError("empty model response")

    candidates: List[str] = [match.group(1) for match in _FENCE_RE.finditer(text)]
    candidates.append(text)

    for candidate in candidates:
        parsed = _decode_candidate(candidate)
        if parsed is not None and isinstance(parsed, expected_type):
            return parsed

    raise ValueError(
        f"model response did not contain JSON of type {expected_type.__name__}"
    )


def ensure_list(value: Any) -> List[Any]:
    """Coerce a scalar, tuple, or None into a list."""
    if value is None:
        return []
    if isinstance(value, list):
        return list(value)
    if isinstance(value, tuple):
        return list(value)
    return [value]


def unique_strings(values: Sequence[Any]) -> List[str]:
    """Return stripped, non-empty strings in first-seen order without duplicates."""
    result: List[str] = []
    seen: set[str] = set()
    for value in values:
        text = str(value).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        result.append(text)
    return result


def prefer(*values: Any) -> Any:
    """Return the first value that is not ``None`` or an empty string."""
    for value in values:
        if value not in (None, ""):
            return value
    return None


# ----------------------------------------------------------------------
# Output contract
# ----------------------------------------------------------------------


def ok_result(results: List[Any]) -> Dict[str, Any]:
    """Build a successful output contract payload."""
    return {"ok": True, "results": results}


def error_result(error: str, results: Optional[List[Any]] = None) -> Dict[str, Any]:
    """Build a failed output contract payload."""
    return {"ok": False, "error": error, "results": results or []}


def write_output(payload: Dict[str, Any], stream: Any) -> None:
    """Write a pipeline payload as formatted JSON to ``stream``."""
    json.dump(payload, stream, indent=2, default=str)
    stream.write("\n")
    stream.flush()


# ----------------------------------------------------------------------
# Generic CLI entrypoint
# ----------------------------------------------------------------------


def build_base_parser(description: str) -> argparse.ArgumentParser:
    """Create an argument parser with the shared pipeline CLI flags."""
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument(
        "--project",
        required=True,
        help="Project id passed to the pipeline",
    )
    parser.add_argument(
        "--provider",
        default=None,
        help="Optional model provider override (openai, deepseek, anthropic, gemini)",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Optional model name override",
    )
    return parser


def run_pipeline_cli(
    runner: PipelineRunner,
    *,
    description: str,
    argv: Optional[Sequence[str]] = None,
    stdin: Optional[Any] = None,
    stdout: Optional[Any] = None,
    model: Optional[Any] = None,
    provider_env: Sequence[str] = DEFAULT_PROVIDER_ENV,
    model_env: Sequence[str] = DEFAULT_MODEL_ENV,
) -> int:
    """Generic pipeline CLI loop shared by all MCP layer 1 pipelines.

    Parses the shared flags, reads the prompt from stdin, calls
    ``runner(prompt, project, model=...)``, writes the JSON contract to stdout,
    and returns a process exit code.
    """
    args = build_base_parser(description).parse_args(
        list(argv) if argv is not None else None
    )
    stdin = stdin if stdin is not None else sys.stdin
    stdout = stdout if stdout is not None else sys.stdout

    prompt = stdin.read().strip()
    if not prompt:
        write_output(error_result("no prompt provided on stdin"), stdout)
        return 1

    resolved_model = model
    if resolved_model is None and (args.provider or args.model):
        resolved_model = create_pipeline_model(
            provider=args.provider,
            model=args.model,
            provider_env=provider_env,
            model_env=model_env,
        )

    try:
        result = runner(prompt, args.project, model=resolved_model)
    except Exception as exc:  # noqa: BLE001 - guarantee the output contract
        write_output(error_result(str(exc)), stdout)
        return 1

    if not isinstance(result, dict):
        write_output(error_result("pipeline returned a non-object result"), stdout)
        return 1

    write_output(result, stdout)
    return 0 if result.get("ok") else 1
