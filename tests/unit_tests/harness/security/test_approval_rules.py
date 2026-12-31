# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Persistence precheck for shell "always allow" rules (approval_rules).

Compound / risky shell structures must never become a persistent always-allow
override; a single plain command keeps persisting as an exact ``command``
override.  The behavioral lock covers both the structural precheck and the
``applied`` outcome of the merge entry point.
"""

from __future__ import annotations

import pytest

from openjiuwen.harness.security.approval_rules import (
    _SHELL_APPROVAL_TOOLS,
    _shell_structure_is_persistable,
    merge_permission_allow_rule_into_permissions,
)

COMPOUND_COMMANDS = [
    "if true; then rm -rf ./x; else echo no; fi",  # control flow + destructive rm
    "git add . && git commit -m msg",  # && chain
    "cat app.log | grep error",  # pipe
    "cat <<EOF\nhello\nEOF",  # heredoc
    "echo $(date)",  # command substitution
    "diff <(ls a) <(ls b)",  # process substitution
    "mkdir x; rm -rf ./x",  # ; sequence
]

SIMPLE_COMMANDS = [
    "git status",
    "echo hello",
    "bash -c 'echo hi'",
]


@pytest.mark.parametrize("command", COMPOUND_COMMANDS)
def test_compound_shell_structure_is_not_persistable(command: str) -> None:
    assert _shell_structure_is_persistable(command) is False


@pytest.mark.parametrize("command", SIMPLE_COMMANDS)
def test_simple_shell_command_is_persistable(command: str) -> None:
    assert _shell_structure_is_persistable(command) is True


@pytest.mark.parametrize("command", COMPOUND_COMMANDS)
def test_compound_command_merge_is_not_applied(command: str) -> None:
    perms: dict = {"enabled": True}
    merged, applied = merge_permission_allow_rule_into_permissions(perms, "bash", {"command": command})
    assert applied is False
    assert "approval_overrides" not in merged


@pytest.mark.parametrize("command", SIMPLE_COMMANDS)
def test_simple_command_merge_persists_exact_override(command: str) -> None:
    perms: dict = {"enabled": True}
    merged, applied = merge_permission_allow_rule_into_permissions(perms, "bash", {"command": command})
    assert applied is True
    [override] = merged["approval_overrides"]
    assert override["tools"] == ["bash"]
    assert override["match_type"] == "command"
    assert override["pattern"] == command
    assert override["action"] == "allow"
    assert override.get("id")


def test_repeated_shell_command_merge_reports_not_applied():
    perms: dict = {"enabled": True}
    first, applied_first = merge_permission_allow_rule_into_permissions(perms, "bash", {"command": "ls -la"})
    second, applied_second = merge_permission_allow_rule_into_permissions(
        first, "bash", {"command": "ls -la"}
    )

    assert applied_first is True
    assert applied_second is False
    assert second == first
    assert len(second["approval_overrides"]) == 1


def test_preexisting_identical_shell_override_reports_not_applied():
    existing = {
        "enabled": True,
        "approval_overrides": [
            {
                "id": "user_allow_bash_command_ls_la",
                "tools": ["bash"],
                "match_type": "command",
                "pattern": "ls -la",
                "action": "allow",
            }
        ],
    }

    merged, applied = merge_permission_allow_rule_into_permissions(
        existing, "bash", {"command": "ls -la"}
    )

    assert applied is False
    assert merged == existing


def test_shell_approval_tools_match_shield_builtin_rules() -> None:
    """「记住」的 shell 名单与 security 真源（builtin_rules.SHELL_TOOLS）一致。"""
    from agent_shield.tool_permission.toolguard.builtin_rules import SHELL_TOOLS
    from openjiuwen.harness.security.tool_catalog import _SHELL_TOOLS

    assert _SHELL_APPROVAL_TOOLS == frozenset(SHELL_TOOLS)
    assert _SHELL_TOOLS == frozenset(SHELL_TOOLS)
    # 检视意见「逻辑问题 3」的缺口工具必须在名单里。
    assert {"powershell", "core.powershell"} <= _SHELL_APPROVAL_TOOLS


@pytest.mark.parametrize("tool", ["powershell", "core.powershell"])
def test_powershell_remember_persists_command_override_not_tool_allow(tool: str) -> None:
    """对 powershell 点「永久记住」写命令级 override，而不是 tools.<name>=allow。"""
    command = "Get-ChildItem ./reports"
    perms: dict = {"enabled": True}

    merged, applied = merge_permission_allow_rule_into_permissions(perms, tool, {"command": command})

    assert applied is True
    assert merged.get("tools", {}) == {}
    [override] = merged["approval_overrides"]
    assert override["tools"] == [tool]
    assert override["match_type"] == "command"
    assert override["pattern"] == command
    assert override["action"] == "allow"
