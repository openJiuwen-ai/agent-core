# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""factory 发布配置对 ``shell_allowlist`` 缺键的兜底回归（检视意见「逻辑问题 4」）。

security 端缺键 ≠ 关闭：缺键启用内置 ~30 条命令名单并对名单外命令 DENY。
develop 发布配置通常没有这个键，``build_permission_interrupt_rail`` 必须补
``shell_allowlist: None``（保持旧行为：不启用该组件），否则预期 ASK 的命令
会被静默 DENY。
"""

from __future__ import annotations

import pytest

from agent_shield.tool_permission import PermissionLevel, get_permission_manager
from openjiuwen.harness.security.factory import build_permission_interrupt_rail

_FACTORY_KEY = "factory_shell_allowlist_test"


@pytest.fixture
def factory_key():
    manager = get_permission_manager()
    if manager.has_config(_FACTORY_KEY):
        manager.remove_config(_FACTORY_KEY)
    yield _FACTORY_KEY
    if manager.has_config(_FACTORY_KEY):
        manager.remove_config(_FACTORY_KEY)


def _build(permissions, key):
    return build_permission_interrupt_rail(permissions=permissions, permission_key=key)


def test_missing_shell_allowlist_is_published_as_none(factory_key):
    """配置没有 shell_allowlist 键时发布 None，而不是放任缺键启用 default-30。"""
    rail = _build({"enabled": True, "tools": {"bash": "ask"}}, factory_key)

    assert rail is not None
    assert rail._static_config["shell_allowlist"] is None
    published = dict(get_permission_manager().get_config(factory_key))
    assert published["shell_allowlist"] is None


def test_explicit_shell_allowlist_is_passed_through(factory_key):
    """显式名单照常透传，不被 None 覆盖。"""
    rail = _build(
        {"enabled": True, "shell_allowlist": ["echo", "ls"]}, factory_key
    )

    assert rail is not None
    published = dict(get_permission_manager().get_config(factory_key))
    assert published["shell_allowlist"] == ["echo", "ls"]


@pytest.mark.asyncio
async def test_unlisted_bash_command_falls_back_to_baseline_not_denied(factory_key):
    """无名单时未列出的 bash 命令按基线 ASK，不被 allowlist 组件 DENY。"""
    rail = _build({"enabled": True, "tools": {"bash": "ask"}}, factory_key)
    assert rail is not None

    result = await get_permission_manager().check_permission(
        "bash", {"command": "totally-unknown-binary --flag"}, factory_key
    )

    assert result.permission == PermissionLevel.ASK
