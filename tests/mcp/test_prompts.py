"""Tests for the Bitwig prompt templates."""

import pytest

from bitwig_mcp_server.mcp.prompts import BitwigPrompts


@pytest.mark.parametrize(
    "name", [prompt.name for prompt in BitwigPrompts.list_prompts()]
)
def test_get_prompt(name: str) -> None:
    messages = BitwigPrompts.get_prompt(name)

    assert [message.role for message in messages] == ["user"]
