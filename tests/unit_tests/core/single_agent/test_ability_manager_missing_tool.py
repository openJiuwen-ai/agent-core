# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""未知工具名派发失败时，错误消息需带上当前可用工具清单。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.foundation.tool import ToolCard, ToolExposure, ToolInfo
from openjiuwen.core.runner import Runner
from openjiuwen.core.single_agent.ability_manager import (
    AbilityExecutionError,
    AbilityManager,
)
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, ModelCallInputs


def _call(name: str) -> ToolCall:
    return ToolCall(id="call-missing", type="function", name=name, arguments="{}")


@pytest.mark.level0
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tools", "expected"),
    [
        ([ToolInfo(name="tool_search"), ToolInfo(name="read_file")], "read_file, tool_search"),
        ([], "(none)"),
    ],
)
async def test_missing_tool_error_lists_model_visible_tools(
    monkeypatch: pytest.MonkeyPatch, tools: list[ToolInfo], expected: str,
) -> None:
    manager = AbilityManager(owner_id="missing-tool-test")
    manager.add(ToolCard(id="skill_tool", name="skill_tool", exposure=ToolExposure.DEFERRED))
    manager.add(ToolCard(id="read_file", name="read_file"))
    manager.add(ToolCard(id="tool_search", name="tool_search"))
    monkeypatch.setattr(Runner.resource_mgr, "get_tool", lambda **_kwargs: None)
    ctx = AgentCallbackContext(
        agent=SimpleNamespace(agent_callback_manager=SimpleNamespace(execute=AsyncMock())),
        inputs=ModelCallInputs(tools=tools),
    )

    [(_, tool_message)] = await manager.execute(ctx, _call("python"), session=None)

    assert tool_message.content == (
        f"Ability not found in resource_mgr: python. Available tools: {expected}"
    )


@pytest.mark.level0
@pytest.mark.asyncio
async def test_missing_tool_error_without_model_context(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = AbilityManager(owner_id="missing-tool-no-context")
    manager.add(ToolCard(id="read_file", name="read_file"))
    monkeypatch.setattr(Runner.resource_mgr, "get_tool", lambda **_kwargs: None)

    with pytest.raises(AbilityExecutionError) as exc_info:
        await manager._execute_single_tool_call(_call("python"), session=None)

    assert exc_info.value.tool_message.content == "Ability not found in resource_mgr: python"
