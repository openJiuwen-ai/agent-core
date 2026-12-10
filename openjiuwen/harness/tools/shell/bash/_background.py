# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Foreground timeout background policy for BashTool."""

from __future__ import annotations

import re

_CD_PREFIX_RE = re.compile(
    r"""^\s*cd\s+(?:"[^"]*"|'[^']*'|[^\s;&|]+)\s*(?:&&|;|\|\|)\s*(?P<rest>.*?)\s*$"""
)
_SLEEP_RE = re.compile(
    r"^(?:command\s+)?(?:[^\s;&|<>]*/)?sleep(?:\s+\d+(?:\.\d+)?[smhd]?)+$"
)


def is_pure_sleep_command(command: str) -> bool:
    """Return True only for a command whose sole useful effect is waiting."""
    cmd = (command or "").strip()
    if not cmd or "\n" in cmd or "\r" in cmd:
        return False

    match = _CD_PREFIX_RE.match(cmd)
    if match is not None:
        cmd = match.group("rest").strip()

    if cmd.endswith(";"):
        cmd = cmd[:-1].rstrip()

    return _SLEEP_RE.fullmatch(cmd) is not None


_PS_SLEEP_RE = re.compile(
    r"^(?:start-)?sleep(?:\s+-seconds\s+|\s+)(\d+(?:\.\d+)?)$",
    re.IGNORECASE,
)


def is_pure_sleep_command_powershell(command: str) -> bool:
    """Return True only for a PowerShell command whose sole effect is waiting."""
    cmd = (command or "").strip()
    if not cmd or "\n" in cmd or "\r" in cmd:
        return False
    if cmd.endswith(";"):
        cmd = cmd[:-1].rstrip()
    return _PS_SLEEP_RE.fullmatch(cmd) is not None


__all__ = ["is_pure_sleep_command", "is_pure_sleep_command_powershell"]
