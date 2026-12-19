# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Shared tool-name catalogs for allow-always helpers.

Production decisions go through agent_shield; this module only re-exports the
shell tool name set that core persistence helpers still need.  The set itself
is the security-repo truth (``agent_shield.tool_permission.toolguard.
builtin_rules.SHELL_TOOLS``: bash / powershell / core.powershell /
mcp_exec_command / create_terminal) — do not fork a local copy.
"""

from __future__ import annotations

try:
    from agent_shield.tool_permission.toolguard.builtin_rules import (
        SHELL_TOOLS as _SHIELD_SHELL_TOOLS,
    )
except ModuleNotFoundError:  # pragma: no cover — 受限子进程降级（同 harness/security/models.py）
    _SHIELD_SHELL_TOOLS = ()

# TODO(security-sync): 判定真源是 agent_shield builtin_rules.SHELL_TOOLS；
# 这里只做 re-export，security 端名单变化自动跟随，禁止在本仓手工补名单。
_SHELL_TOOLS = frozenset(_SHIELD_SHELL_TOOLS)
