# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""未知工具名派发失败时，错误消息需带上当前可用工具清单。"""

from __future__ import annotations

import pytest

from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.foundation.tool import ToolCard
from openjiuwen.core.runner import Runner
from openjiuwen.core.single_agent.ability_manager import (
    AbilityExecutionError,
    AbilityManager,
)


def _call(name: str) -> ToolCall:
    return ToolCall(id="call-missing", type="function", name=name, arguments="{}")


@pytest.mark.level0
@pytest.mark.asyncio
async def test_missing_tool_error_lists_registered_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = AbilityManager(owner_id="missing-tool-test")
    manager.add(ToolCard(id="skill_tool", name="skill_tool"))
    manager.add(ToolCard(id="read_file", name="read_file"))
    monkeypatch.setattr(Runner.resource_mgr, "get_tool", lambda **_kwargs: None)

    with pytest.raises(AbilityExecutionError) as exc_info:
        await manager._execute_single_tool_call(_call("python"), session=None)

    error = exc_info.value
    message = error.tool_message.content
    assert "Ability not found in resource_mgr: python" in message
    assert "Available tools:" in message
    assert "read_file" in message
    assert "skill_tool" in message
    # 清单按名称排序，便于模型稳定读取。
    available_part = message.split("Available tools: ", 1)[1]
    assert available_part == "read_file, skill_tool"


@pytest.mark.level0
@pytest.mark.asyncio
async def test_missing_tool_error_when_no_tools_registered(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = AbilityManager(owner_id="missing-tool-empty")
    monkeypatch.setattr(Runner.resource_mgr, "get_tool", lambda **_kwargs: None)

    with pytest.raises(AbilityExecutionError) as exc_info:
        await manager._execute_single_tool_call(_call("python"), session=None)

    assert "Available tools: (none)" in exc_info.value.tool_message.content
