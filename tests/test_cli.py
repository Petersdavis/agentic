"""Tests for the interactive CLI command surface."""

from __future__ import annotations

import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from cli.cli import Cli, parse_command  # noqa: E402


def test_parse_freeform_prompt():
    cmd = parse_command("hello world")
    assert cmd.kind == "prompt"
    assert cmd.prompt == "hello world"


def test_parse_agent_command():
    cmd = parse_command("/worker fix the tests")
    assert cmd.kind == "agent"
    assert cmd.target == "worker"
    assert cmd.prompt == "fix the tests"


def test_parse_project_query_execute_exit():
    assert parse_command("/project 2").kind == "project"
    assert parse_command("/project 2").target == "2"
    assert parse_command("/project demo").target == "demo"

    query = parse_command("/query memory what is x")
    assert query.kind == "query"
    assert query.target == "memory"
    assert query.prompt == "what is x"

    assert parse_command("/execute").kind == "execute"
    assert parse_command("/run").kind == "execute"
    assert parse_command("/exit").kind == "exit"
    assert parse_command("/die").kind == "exit"


def test_handle_input_echoes_defaults():
    cli = Cli(output=lambda _: None)
    assert cli.handle_input("hello").output == "echo: hello"
    assert cli.handle_input("/worker do it").output == "echo [worker]: do it"
    assert cli.handle_input("/query memory look").output == "echo [query:memory]: look"
    result = cli.handle_input("/exit")
    assert result.should_exit is True


def test_active_project_switching():
    cli = Cli(output=lambda _: None)
    assert cli.handle_input("/project demo").output == "active project: demo"
    assert cli.active_project == "demo"
    assert cli.handle_input("/run").output == "echo [execute:demo]:"


def test_custom_prompt_handler():
    cli = Cli(on_prompt=lambda prompt: f"reply: {prompt}", output=lambda _: None)
    assert cli.handle_input("hi").output == "reply: hi"
