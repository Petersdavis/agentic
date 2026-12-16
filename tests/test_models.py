import pytest
from models import (
    load_role_prompt,
    get_model_for_role,
    get_role_prompt_template,
    get_agent_with_tools,
)


def test_load_role_prompts():
    for role in ["coder", "code_writer", "reviewer", "planner", "task_chunker", "orchestrator", "product", "groomer"]:
        prompt = load_role_prompt(role)
        assert len(prompt) > 20
        assert "ROLE:" in prompt


def test_model_role_instantiations():
    # Coder -> DeepSeek
    coder_model = get_model_for_role("coder")
    assert coder_model.model_name == "deepseek-chat"
    assert "deepseek" in str(coder_model.openai_api_base).lower()

    # Reviewer -> OpenAI
    reviewer_model = get_model_for_role("reviewer")
    assert reviewer_model.model_name == "gpt-4o"

    # Orchestrator -> OpenAI
    orch_model = get_model_for_role("orchestrator")
    assert orch_model.model_name == "gpt-4o"


def test_role_prompt_template():
    tpl = get_role_prompt_template("code_writer")
    messages = tpl.format_messages()
    assert len(messages) >= 1
    assert "Code Writer" in messages[0].content


def test_agent_with_tools_binding():
    coder_agent = get_agent_with_tools("coder")
    # Verify tools are bound
    assert hasattr(coder_agent, "tools") or hasattr(coder_agent, "kwargs")
