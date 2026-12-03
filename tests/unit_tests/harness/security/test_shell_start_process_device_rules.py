# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Builtin shell rule: device/system URI access asks before running.

The rule covers camera, microphone, photo, sound-recorder and settings URIs
(``ms-settings:``, ``ms-photos:``, ``microsoft.windows.``, ``camera:``,
``soundrecorder:``, ``capture:``) whether the URI is invoked directly or
launched via ``Start-Process``/``saps``/``start``/``explorer``/
``Invoke-Item``/``ii``, including path-qualified launchers and PowerShell
script blocks. Unrelated commands, including URI-like words merely passed as
arguments of other tools, keep the host default.
"""

from __future__ import annotations

import pytest

from openjiuwen.harness.security.models import PermissionLevel
from openjiuwen.harness.security.permission_engine.toolguard.builtin_rules import (
    inline_package_command_rules,
)
from openjiuwen.harness.security.tiered_policy import evaluate_tiered_policy

DEVICE_RULE_ID = "shell_start_process_device_access"


def _cfg() -> dict:
    return inline_package_command_rules({
        "enabled": True,
        "tools": {"bash": "allow", "powershell": "allow"},
        "defaults": {"*": "allow"},
        "file_guard": {"enabled": False},
        "rules": [],
    })


def _evaluate(
        command: str, tool: str = "bash",
) -> tuple[PermissionLevel, str]:
    return evaluate_tiered_policy(_cfg(), tool, {"command": command})


@pytest.mark.parametrize("command", [
    "Start-Process ms-settings:privacy-microphone",
    "Start-Process ms-settings:privacy-camera",
    "Start-Process microsoft.windows.camera:",
    "Start-Process 'ms-photos:'",
    "Start-Process ms-actioncenter:",
    "Start-Process soundrecorder:",
    "Start-Process camera:",
    "Start-Process capture:",
    "& {Start-Process ms-settings:privacy-camera}",
    "ms-settings:privacy-camera",
    "camera:",
    "soundrecorder:",
    "start ms-settings:privacy-camera",
    'start "" camera:',
    "explorer.exe ms-settings:privacy-camera",
    "C:\\Windows\\explorer.exe ms-settings:privacy-camera",
    '& "C:\\Windows\\explorer.exe" ms-settings:privacy-camera',
    '& "C:\\Windows\\System32\\explorer.exe" camera:',
    "Invoke-Item ms-settings:privacy-camera",
    "ii ms-settings:privacy-camera",
    "saps ms-settings:privacy-camera",
    'powershell -Command "Start-Process soundrecorder:"',
    'pwsh -c "Start-Process ms-settings:privacy-camera"',
    "cmd.exe /c start camera:",
    "echo hi; ms-settings:privacy-camera",
    "cmd /c start ms-settings:privacy-camera",
])
def test_device_uri_access_asks(command: str) -> None:
    level, rule = _evaluate(command)
    assert level == PermissionLevel.ASK
    assert DEVICE_RULE_ID in rule


def test_device_uri_access_asks_on_powershell_tool() -> None:
    command = "Start-Process ms-settings:privacy-microphone"
    level, rule = _evaluate(command, tool="powershell")
    assert level == PermissionLevel.ASK
    assert DEVICE_RULE_ID in rule


@pytest.mark.parametrize("command", [
    "Start-Process notepad.exe",
    'Start-Process "C:\\Program Files\\App\\app.exe"',
    'Start-Process "C:\\Program Files\\Screen Capture\\tool.exe"',
    "Start-Process notepad.exe recapture.txt",
    "start capture.png",
    "start camera.png",
    "Start-Process webcamera:",
    "Get-Process camera:",
    "echo hello",
    "git status",
    'echo "see ms-settings: docs"',
    'grep -rn "camera:" docs/',
    "explorer .",
])
def test_unrelated_commands_stay_allowed(command: str) -> None:
    level, rule = _evaluate(command)
    assert level == PermissionLevel.ALLOW
    assert DEVICE_RULE_ID not in rule


def test_image_kill_not_treated_as_device_launch() -> None:
    """``taskkill /IM explorer.exe`` is a mass-kill concern, not device access.

    Only this rule is kept in the config so the assertion is about this
    rule's own verdict, not the winning rule of the branch's full ruleset.
    """
    cfg = _cfg()
    cfg["rules"] = [
        rule for rule in (cfg.get("rules") or [])
        if isinstance(rule, dict) and rule.get("id") == DEVICE_RULE_ID
    ]
    level, rule = evaluate_tiered_policy(
        cfg, "bash", {"command": "taskkill /F /IM explorer.exe"},
    )
    assert level == PermissionLevel.ALLOW
    assert DEVICE_RULE_ID not in rule
