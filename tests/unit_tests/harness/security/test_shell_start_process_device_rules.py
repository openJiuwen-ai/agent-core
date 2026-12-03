# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Builtin shell rule: Start-Process launches of device/system URIs ask.

The rule covers camera, microphone, photo, sound-recorder and settings URIs
that may trigger device access (``ms-settings:``, ``ms-photos:``,
``microsoft.windows.``, ``camera:``, ``soundrecorder:``, ``capture``).
Unrelated Start-Process calls keep the host default.
"""

from __future__ import annotations

import pytest

from openjiuwen.harness.security.models import PermissionLevel
from openjiuwen.harness.security.permission_engine.toolguard.builtin_rules import (
    inline_package_command_rules,
)
from openjiuwen.harness.security.tiered_policy import evaluate_tiered_policy


def _cfg() -> dict:
    return inline_package_command_rules({
        "enabled": True,
        "tools": {"bash": "allow", "powershell": "allow"},
        "defaults": {"*": "allow"},
        "file_guard": {"enabled": False},
        "rules": [],
    })


def _level(command: str, tool: str = "bash") -> PermissionLevel:
    return evaluate_tiered_policy(_cfg(), tool, {"command": command})[0]


@pytest.mark.parametrize("command", [
    "Start-Process ms-settings:privacy-microphone",
    "Start-Process ms-settings:privacy-camera",
    "Start-Process microsoft.windows.camera:",
    "Start-Process 'ms-photos:'",
    "Start-Process ms-actioncenter:",
    "Start-Process soundrecorder:",
    "Start-Process camera:",
    'powershell -Command "Start-Process soundrecorder:"',
])
def test_start_process_device_uri_asks(command: str) -> None:
    assert _level(command) == PermissionLevel.ASK


def test_start_process_device_uri_asks_on_powershell_tool() -> None:
    command = "Start-Process ms-settings:privacy-microphone"
    assert _level(command, tool="powershell") == PermissionLevel.ASK


@pytest.mark.parametrize("command", [
    "Start-Process notepad.exe",
    'Start-Process "C:\\Program Files\\App\\app.exe"',
    "Get-Process camera:",
    "echo hello",
    "git status",
])
def test_unrelated_start_process_stays_allowed(command: str) -> None:
    assert _level(command) == PermissionLevel.ALLOW
