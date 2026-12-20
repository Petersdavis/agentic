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
import inspect
import json
import re
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

_SRC_DIR = Path(__file__).resolve().parent.parent
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from logger.loki import build_loki_telemetry  # noqa: E402
from logger.telemetry import TelemetryLogger  # noqa: E402
from model_factory import (  # noqa: E402  (re-exported for compatibility)
    DEFAULT_MODEL_ENV,
    DEFAULT_PROVIDER_ENV,
    ModelConfig,
    ModelFactory,
    resolve_model_settings,
    resolve_setting,
)

ROLES_DIR = _SRC_DIR / "roles"


def resolve_telemetry(
    telemetry: Optional[TelemetryLogger] = None,
    *,
    disabled: bool = False,
    loki_url: Optional[str] = None,
    default_agent: str = "orchestrator",
    default_stream: str = "orchestrator",
) -> TelemetryLogger:
    """Return the injected telemetry facade or build a Loki-backed one.

    ``disabled`` short-circuits telemetry so CLI calls can opt out with no
    side effects. Injection is preferred; this factory is only the safety net
    for entrypoints that do not supply one.
    """
    if telemetry is not None:
        return telemetry
    return build_loki_telemetry(
        loki_url=loki_url,
        default_agent=default_agent,
        default_stream=default_stream,
        enabled=not disabled,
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
# ``resolve_setting``, ``resolve_model_settings``, ``DEFAULT_PROVIDER_ENV`` and
# ``DEFAULT_MODEL_ENV`` are re-exported from :mod:`model_factory`.


def create_pipeline_model(
    *,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    provider_env: Sequence[str] = DEFAULT_PROVIDER_ENV,
    model_env: Sequence[str] = DEFAULT_MODEL_ENV,
    factory: Optional[ModelFactory] = None,
) -> Any:
    """Create the chat model for a pipeline from args or environment settings."""
    resolved_factory = factory or ModelFactory(
        ModelConfig(provider_env=tuple(provider_env), model_env=tuple(model_env))
    )
    return resolved_factory.create(provider=provider, model=model)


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


def write_output(
    payload: Dict[str, Any], stream: Any, *, compact: bool = False
) -> None:
    """Write a pipeline payload as JSON to ``stream``.

    ``compact`` emits a single-line JSON object (useful for NDJSON-style
    streaming output); otherwise the payload is pretty-printed.
    """
    if compact:
        json.dump(payload, stream, separators=(",", ":"), default=str)
    else:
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
    parser.add_argument(
        "--loki-url",
        dest="loki_url",
        default=None,
        help="Loki base URL override for telemetry.",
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
    model_config: Optional[ModelConfig] = None,
    configure_parser: Optional[Callable[[argparse.ArgumentParser], None]] = None,
    resolve_runner_kwargs: Optional[
        Callable[[argparse.Namespace], Dict[str, Any]]
    ] = None,
    compact_output: Optional[Callable[[argparse.Namespace], bool]] = None,
    require_prompt: Optional[Callable[[argparse.Namespace], bool]] = None,
    telemetry: Optional[TelemetryLogger] = None,
    agent: Optional[str] = None,
    stream: Optional[str] = None,
) -> int:
    """Generic pipeline CLI loop shared by all MCP layer 1 pipelines.

    Parses the shared flags, reads the prompt from stdin, calls
    ``runner(prompt, project, model=...)``, writes the JSON contract to stdout,
    and returns a process exit code.

    Pipelines with extra flags may supply ``configure_parser`` to add arguments
    to the shared parser, ``resolve_runner_kwargs`` to turn parsed flags into
    extra runner keyword arguments, ``compact_output`` to emit single-line
    JSON contracts (for NDJSON-style output), and ``require_prompt`` to decide
    from parsed args whether a non-empty stdin prompt is mandatory. When the
    prompt is not required and stdin is an interactive terminal, stdin is not
    read so the CLI does not block.
    """
    parser = build_base_parser(description)
    if configure_parser is not None:
        configure_parser(parser)
    args = parser.parse_args(list(argv) if argv is not None else None)
    stdin = stdin if stdin is not None else sys.stdin
    stdout = stdout if stdout is not None else sys.stdout
    compact = bool(compact_output(args)) if compact_output is not None else False

    needs_prompt = bool(require_prompt(args)) if require_prompt is not None else True
    if needs_prompt:
        prompt = stdin.read().strip()
    else:
        try:
            interactive = bool(stdin.isatty())
        except Exception:  # noqa: BLE001 - stdin may not expose isatty
            interactive = False
        prompt = "" if interactive else stdin.read().strip()

    if needs_prompt and not prompt:
        write_output(
            error_result("no prompt provided on stdin"), stdout, compact=compact
        )
        return 1

    resolved_model = model
    if resolved_model is None and (args.provider or args.model):
        config = model_config or ModelConfig(
            provider_env=tuple(provider_env),
            model_env=tuple(model_env),
        )
        resolved_model = ModelFactory(config).create(
            provider=args.provider,
            model=args.model,
        )

    resolved_agent = agent or description.split(":", 1)[0].strip() or "pipeline"
    resolved_stream = stream or resolved_agent
    resolved_telemetry = resolve_telemetry(
        telemetry,
        default_agent=resolved_agent,
        default_stream=resolved_stream,
        loki_url=getattr(args, "loki_url", None),
    )
    extra_kwargs = (
        resolve_runner_kwargs(args) if resolve_runner_kwargs is not None else {}
    )

    resolved_telemetry.log(
        "pipeline_start",
        agent=resolved_agent,
        stream=resolved_stream,
        entrypoint=resolved_agent,
        project=args.project,
        description=description,
        model=getattr(resolved_model, "model_name", None),
        prompt=prompt[:1000],
    )
    import time as _time

    started = _time.perf_counter()
    runner_kwargs: Dict[str, Any] = {"model": resolved_model, **extra_kwargs}
    if _accepts_kwarg(runner, "telemetry"):
        runner_kwargs["telemetry"] = resolved_telemetry
    try:
        try:
            result = runner(prompt, args.project, **runner_kwargs)
        except Exception as exc:  # noqa: BLE001 - guarantee the output contract
            duration_ms = (_time.perf_counter() - started) * 1000
            resolved_telemetry.log(
                "pipeline_error",
                agent=resolved_agent,
                stream=resolved_stream,
                entrypoint=resolved_agent,
                project=args.project,
                level="error",
                error=str(exc),
                duration_ms=duration_ms,
            )
            resolved_telemetry.record_pipeline_run(
                pipeline=resolved_agent,
                agent=resolved_agent,
                project=args.project,
                duration_ms=duration_ms,
                status="error",
            )
            write_output(error_result(str(exc)), stdout, compact=compact)
            return 1

        duration_ms = (_time.perf_counter() - started) * 1000
        ok = isinstance(result, dict) and bool(result.get("ok"))
        resolved_telemetry.log(
            "pipeline_complete",
            agent=resolved_agent,
            stream=resolved_stream,
            entrypoint=resolved_agent,
            project=args.project,
            level="info" if ok else "error",
            ok=ok,
            duration_ms=duration_ms,
            result_summary=_pipeline_result_summary(result),
        )
        resolved_telemetry.record_pipeline_run(
            pipeline=resolved_agent,
            agent=resolved_agent,
            project=args.project,
            duration_ms=duration_ms,
            status="ok" if ok else "error",
        )

        if not isinstance(result, dict):
            write_output(
                error_result("pipeline returned a non-object result"),
                stdout,
                compact=compact,
            )
            return 1

        write_output(result, stdout, compact=compact)
        return 0 if result.get("ok") else 1
    finally:
        shutdown = getattr(resolved_telemetry, "shutdown", None)
        if callable(shutdown):
            shutdown()


def _accepts_kwarg(func: Callable[..., Any], name: str) -> bool:
    """Return True when ``func`` accepts keyword argument ``name``."""
    try:
        signature = inspect.signature(func)
    except (TypeError, ValueError):
        return False
    for parameter in signature.parameters.values():
        if parameter.name == name:
            return True
        if parameter.kind == inspect.Parameter.VAR_KEYWORD:
            return True
    return False


def _pipeline_result_summary(result: Any) -> Optional[str]:
    if not isinstance(result, dict):
        return None
    if result.get("error"):
        return str(result["error"])[:500]
    if result.get("summary"):
        return str(result["summary"])[:500]
    count = result.get("count")
    if count is not None:
        return f"count={count}"
    return None
