"""Tests for extra-context injection (``dag_schema.context``)."""

from __future__ import annotations

import pytest

from dag_schema.context import (
    ContextResolutionError,
    NodeContext,
    resolve_context,
    resolve_node_context,
)
from dag_schema.types import ContextInjection, Node


def test_resolve_text_block():
    ctx = resolve_context([ContextInjection(text="hello", role="context")])
    assert len(ctx.entries) == 1
    entry = ctx.entries[0]
    assert entry.source == "text"
    assert entry.value == "hello"
    assert entry.role == "context"


def test_resolve_state_key_string_and_list():
    state = {"memory_context": "mem block", "suggested_skills": ["a", "b"]}
    ctx = resolve_context(
        [
            ContextInjection(state_key="memory_context", role="memory"),
            ContextInjection(state_key="suggested_skills", role="skill"),
        ],
        state,
    )
    assert ctx.entries[0].value == "mem block"
    assert ctx.entries[1].value == "a\nb"


def test_resolve_file_relative_to_repo_root(tmp_path):
    (tmp_path / "soul.md").write_text("SOUL CONTENT", encoding="utf-8")
    ctx = resolve_context(
        [ContextInjection(file="soul.md", role="soul")],
        repo_root=tmp_path,
    )
    assert ctx.entries[0].value == "SOUL CONTENT"
    assert ctx.entries[0].origin == "soul.md"


def test_missing_required_file_raises(tmp_path):
    with pytest.raises(ContextResolutionError):
        resolve_context(
            [ContextInjection(file="missing.md", role="soul")],
            repo_root=tmp_path,
        )


def test_missing_optional_file_is_empty(tmp_path):
    ctx = resolve_context(
        [ContextInjection(file="missing.md", role="soul", optional=True)],
        repo_root=tmp_path,
    )
    assert ctx.entries[0].value == ""


def test_missing_required_state_key_raises():
    with pytest.raises(ContextResolutionError):
        resolve_context([ContextInjection(state_key="nope")], {})


def test_missing_optional_state_key_is_empty():
    ctx = resolve_context([ContextInjection(state_key="nope", optional=True)], {})
    assert ctx.entries[0].value == ""


def test_entry_with_no_source_raises():
    with pytest.raises(ContextResolutionError):
        resolve_context([ContextInjection()])


def test_entry_with_two_sources_raises():
    with pytest.raises(ContextResolutionError):
        resolve_context([ContextInjection(text="x", state_key="y")])


def test_default_role_is_context():
    ctx = resolve_context([ContextInjection(text="x")])
    assert ctx.entries[0].role == "context"


def test_by_role_and_roles():
    ctx = resolve_context(
        [
            ContextInjection(text="sys", role="system_prompt"),
            ContextInjection(text="mem", role="memory"),
            ContextInjection(text="sys2", role="system_prompt"),
        ]
    )
    assert len(ctx.by_role("system_prompt")) == 2
    assert ctx.roles() == ("system_prompt", "memory")


def test_system_and_user_blocks():
    ctx = resolve_context(
        [
            ContextInjection(text="sys", role="system_prompt"),
            ContextInjection(text="mem", role="memory"),
        ]
    )
    assert ctx.system_blocks() == ("sys",)
    assert ctx.user_blocks() == ("mem",)


def test_get_by_label():
    ctx = resolve_context([ContextInjection(text="x", label="soul")])
    assert ctx.get("soul") is not None
    assert ctx.get("missing") is None


def test_render_contains_roles_and_values():
    ctx = resolve_context(
        [
            ContextInjection(text="SYS", role="system_prompt"),
            ContextInjection(text="MEM", role="memory", label="recall"),
        ]
    )
    rendered = ctx.render()
    assert "## system_prompt" in rendered
    assert "## memory: recall" in rendered
    assert "SYS" in rendered and "MEM" in rendered


def test_empty_context_renders_empty():
    assert NodeContext().render() == ""
    assert NodeContext().is_empty()


def test_resolve_node_context_uses_node_context():
    node = Node(id="n", verb="route", context=(ContextInjection(text="hi"),))
    ctx = resolve_node_context(node)
    assert ctx.entries[0].value == "hi"


def test_to_dict_roundtrip():
    ctx = resolve_context([ContextInjection(text="x", role="context")])
    payload = ctx.to_dict()
    assert payload["entries"][0]["value"] == "x"
