# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""skill_permissions.json 的 shell 工具整工具 allow 黑名单与真源一致性。"""

from __future__ import annotations

import pytest
from agent_shield.tool_permission.toolguard.builtin_rules import SHELL_TOOLS

from openjiuwen.harness.security.skill_authorization.schema import (
    SHELL_PERMISSION_TOOLS,
    SkillPermissionValidationError,
    validate_skill_permission,
)


def test_shell_permission_tools_covers_the_security_shell_tool_set() -> None:
    """整工具 allow 黑名单必须覆盖 agent_shield 的 shell 工具真源。"""
    assert set(SHELL_TOOLS) <= set(SHELL_PERMISSION_TOOLS)


@pytest.mark.parametrize(
    "tool",
    ["bash", "powershell", "core.powershell", "mcp_exec_command", "create_terminal"],
)
def test_whole_tool_allow_for_shell_tool_is_rejected(tool: str) -> None:
    with pytest.raises(SkillPermissionValidationError) as exc_info:
        validate_skill_permission({"permissions": {"tools": {tool: "allow"}}})
    assert tool in str(exc_info.value)


@pytest.mark.parametrize("tool", [" powershell", "powershell ", "\tcore.powershell"])
def test_whitespace_padded_shell_tool_allow_is_rejected(tool: str) -> None:
    """键在归一化时会被 strip，带首尾空白不能绕过整工具 allow 黑名单。"""
    with pytest.raises(SkillPermissionValidationError) as exc_info:
        validate_skill_permission({"permissions": {"tools": {tool: "allow"}}})
    assert "powershell" in str(exc_info.value)


@pytest.mark.parametrize("level", ["ask", "deny"])
@pytest.mark.parametrize("tool", ["powershell", "core.powershell"])
def test_shell_tool_can_still_be_tightened(tool: str, level: str) -> None:
    validate_skill_permission({"permissions": {"tools": {tool: level}}})
