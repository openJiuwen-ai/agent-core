# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""``PermissionInterruptRail.uninit`` 不得清空共享 ``default`` key 的回归。

``permission_key`` 默认为 ``default``，进程内所有未单独给 key 的 Agent 共用这一份；
``uninit`` 对 default 发布空配置会把仍在运行的其它 Agent 变成「未启用 = ALLOW」
（检视意见「逻辑问题 2」）。契约：

- default key 的 ``uninit`` 保留已发布配置；
- 构造时未传 ``config`` 的 rail 同样不动 default；
- 非 default key 的 ``uninit`` 仍移除登记。
"""

from __future__ import annotations

import pytest

from agent_shield.tool_permission import PermissionLevel, get_permission_manager
from openjiuwen.harness.rails.security.tool_security_rail import PermissionInterruptRail
from openjiuwen.harness.security.permission_key import DEFAULT_KEY


@pytest.fixture
def default_config_snapshot():
    manager = get_permission_manager()
    snapshot = dict(manager.get_config(DEFAULT_KEY))
    yield
    manager.update_config(snapshot, DEFAULT_KEY)


@pytest.mark.asyncio
async def test_uninit_keeps_default_config_for_still_running_agents(default_config_snapshot):
    """共享 default 的 rail A uninit 后，rail B 发布的策略判定仍有效。"""
    rail_a = PermissionInterruptRail(
        config={"enabled": True, "tools": {"doc_tool": "deny"}}
    )
    rail_b = PermissionInterruptRail()
    owner_a, owner_b = object(), object()
    rail_a.init(owner_a)
    rail_b.init(owner_b)

    rail_a.uninit(owner_a)

    manager = get_permission_manager()
    published = dict(manager.get_config(DEFAULT_KEY))
    assert published.get("tools", {}).get("doc_tool") == "deny"
    result = await manager.check_permission("doc_tool", {}, DEFAULT_KEY)
    assert result.permission == PermissionLevel.DENY
    # default key 的配置在 manager 侧完好（本地镜像为空的 rail 不影响共享判定）。
    assert manager.has_config(DEFAULT_KEY)

    rail_b.uninit(owner_b)
    assert dict(manager.get_config(DEFAULT_KEY)).get("tools", {}).get("doc_tool") == "deny"


def test_uninit_without_published_config_does_not_blank_default(default_config_snapshot):
    """构造时未传 config 的 rail uninit 同样不得清空 default 的既有配置。"""
    manager = get_permission_manager()
    manager.update_config({"enabled": True, "tools": {"doc_tool": "deny"}}, DEFAULT_KEY)
    rail = PermissionInterruptRail()
    owner = object()
    rail.init(owner)

    rail.uninit(owner)

    assert dict(manager.get_config(DEFAULT_KEY)).get("tools", {}).get("doc_tool") == "deny"


def test_uninit_still_removes_non_default_key(default_config_snapshot):
    """非 default key 的 uninit 仍移除登记。"""
    manager = get_permission_manager()
    rail = PermissionInterruptRail(
        config={"enabled": True, "tools": {"doc_tool": "deny"}},
        permission_key="session-key-uninit-test",
    )
    owner = object()
    rail.init(owner)
    assert manager.has_config("session-key-uninit-test")

    rail.uninit(owner)

    assert not manager.has_config("session-key-uninit-test")
