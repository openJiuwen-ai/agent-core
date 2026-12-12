# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Tests for tool-call argument parsing in AbilityManager."""

from __future__ import annotations

import pytest

from openjiuwen.core.foundation.llm import ToolCall
from openjiuwen.core.foundation.tool import LocalFunction, ToolCard
from openjiuwen.core.runner import Runner
from openjiuwen.core.single_agent.ability_manager import AbilityManager


@pytest.mark.parametrize("raw", ["", "   ", "\n\t "])
def test_empty_tool_arguments_parse_as_empty_object(raw: str) -> None:
    parsed, repaired = AbilityManager._parse_tool_arguments_with_repair(raw)

    assert parsed == {}
    assert repaired is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("{}", {}),
        ('{"file_path": "a.txt"}', {"file_path": "a.txt"}),
        ('{"file_path": "a.txt"', {"file_path": "a.txt"}),
    ],
)
def test_existing_argument_parsing_is_unchanged(raw: str, expected: dict) -> None:
    parsed, _ = AbilityManager._parse_tool_arguments_with_repair(raw)

    assert parsed == expected


def test_malformed_tool_arguments_still_raise() -> None:
    with pytest.raises(ValueError, match="Invalid tool arguments JSON"):
        AbilityManager._parse_tool_arguments_with_repair('{"file_path": }')


@pytest.mark.asyncio
async def test_zero_argument_tool_executes_with_empty_arguments() -> None:
    await Runner.start()
    manager = AbilityManager(owner_id="ac12-test")
    card = ToolCard(id="no_args", name="no_args", description="zero-argument tool")

    async def _func(**_):
        return "executed"

    tool = LocalFunction(card=card, func=_func)
    manager.add_ability(tool.card, tool)
    try:
        for arguments in ("", "   "):
            result, _ = await manager._execute_single_tool_call(
                ToolCall(
                    id=f"call-{len(arguments)}",
                    type="function",
                    name="no_args",
                    arguments=arguments,
                ),
                session=None,
            )
            assert result == "executed"
    finally:
        manager.remove_ability("no_args")
        await Runner.stop()
