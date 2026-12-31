# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Shell auto-confirm keys must be command-based for all injected shell tools."""

from __future__ import annotations

import json

from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.harness.rails.security.tool_security_rail import PermissionInterruptRail
from openjiuwen.harness.security.models import PermissionLevel, PermissionResult


def _call(name: str, command: str) -> ToolCall:
    return ToolCall(
        id="t1",
        type="function",
        name=name,
        arguments=json.dumps({"command": command}),
    )


def test_powershell_auto_confirm_key_is_command_based_like_bash() -> None:
    rail = PermissionInterruptRail(
        config={
            "enabled": True,
            "tools": {"bash": "ask", "powershell": "ask"},
            "defaults": {"*": "allow"},
            "rules": [],
        }
    )
    bash_key = rail._get_auto_confirm_key(_call("bash", "Get-ChildItem"))
    ps_key = rail._get_auto_confirm_key(_call("powershell", "Get-ChildItem"))
    assert bash_key == "bash:Get-ChildItem"
    assert ps_key == "powershell:Get-ChildItem"
    assert ps_key != "powershell"


def test_injected_shell_tool_auto_confirm_key_is_command_based() -> None:
    rail = PermissionInterruptRail(
        config={
            "enabled": True,
            "categories": {"shell": ["run_cmd"]},
            "tools": {"run_cmd": "ask"},
            "defaults": {"*": "allow"},
            "rules": [],
        }
    )
    key = rail._get_auto_confirm_key(_call("run_cmd", "ls"))
    assert key == "run_cmd:ls"


def test_compound_shell_marks_remember_unavailable_metadata() -> None:
    rail = PermissionInterruptRail(
        config={
            "enabled": True,
            "tools": {"bash": "ask"},
            "defaults": {"*": "allow"},
            "rules": [],
        }
    )
    compound = _call("bash", "echo USR_A; echo USR_B")
    simple = _call("bash", "echo USR_ACT")
    # Single-leaf expansion is not persistable but still has a valid session key.
    session_only = _call("bash", "echo $HOME")
    assert rail.remember_unavailable_for_call(compound) is True
    assert rail.remember_unavailable_for_call(simple) is False
    assert rail.remember_unavailable_for_call(session_only) is False

    result = PermissionResult(permission=PermissionLevel.ASK)
    assert rail._build_interrupt_metadata(compound, result).get("remember_unavailable") is True
    assert "remember_unavailable" not in rail._build_interrupt_metadata(simple, result)
