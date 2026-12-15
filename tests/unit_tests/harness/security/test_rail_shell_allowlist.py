# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""直构 ``PermissionInterruptRail`` 对 ``shell_allowlist`` 缺键的兜底回归。

factory（``build_permission_interrupt_rail``）发布前会 ``setdefault`` 补
``shell_allowlist: None``；直构 rail 不经过 factory，缺键时 security 端会启用
内置 ~30 条命令名单并对名单外命令 DENY。缺省补齐现在收敛到 rail 自身的发布
路径（``update_config``），factory 与直构最终发布的配置一致（setdefault 幂等，
factory 侧补一次 + rail 侧再补一次无副作用）。
"""

from __future__ import annotations

import pytest

from agent_shield.tool_permission import PermissionLevel, get_permission_manager
from openjiuwen.harness.rails.security.tool_security_rail import PermissionInterruptRail

_RAIL_KEY = "rail_shell_allowlist_test"


@pytest.fixture
def rail_key():
    manager = get_permission_manager()
    if manager.has_config(_RAIL_KEY):
        manager.remove_config(_RAIL_KEY)
    yield _RAIL_KEY
    if manager.has_config(_RAIL_KEY):
        manager.remove_config(_RAIL_KEY)


def test_direct_construction_publishes_shell_allowlist_none(rail_key):
    """直构（不经 factory）缺 shell_allowlist 键时发布 None，不放任缺键启用 default-30。"""
    PermissionInterruptRail(
        config={"enabled": True, "tools": {"bash": "ask"}},
        permission_key=rail_key,
    )

    published = dict(get_permission_manager().get_config(rail_key))
    assert published["shell_allowlist"] is None


def test_direct_construction_explicit_allowlist_passthrough(rail_key):
    """显式名单照常透传，不被缺省 None 覆盖。"""
    PermissionInterruptRail(
        config={"enabled": True, "shell_allowlist": ["echo", "ls"]},
        permission_key=rail_key,
    )

    published = dict(get_permission_manager().get_config(rail_key))
    assert published["shell_allowlist"] == ["echo", "ls"]


def test_update_config_keeps_existing_allowlist_over_default(rail_key):
    """先发布显式名单，再热更新缺键配置：保留名单，不被缺省 None 覆盖。"""
    rail = PermissionInterruptRail(
        config={"enabled": True, "shell_allowlist": ["echo", "ls"]},
        permission_key=rail_key,
    )
    rail.update_config({"enabled": True, "tools": {"bash": "ask"}})

    published = dict(get_permission_manager().get_config(rail_key))
    assert published["shell_allowlist"] == ["echo", "ls"]


@pytest.mark.asyncio
async def test_unlisted_bash_command_falls_back_to_baseline_not_denied(rail_key):
    """直构后未列出的 bash 命令按基线 ASK，不被 allowlist 组件 DENY。"""
    PermissionInterruptRail(
        config={"enabled": True, "tools": {"bash": "ask"}},
        permission_key=rail_key,
    )

    result = await get_permission_manager().check_permission(
        "bash", {"command": "totally-unknown-binary --flag"}, rail_key
    )

    assert result.permission == PermissionLevel.ASK
