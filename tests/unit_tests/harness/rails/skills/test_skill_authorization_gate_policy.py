# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""SkillAuthorizationRail DENY 预判走 ``PermissionManager`` 真实路径的回归。

锁定两个契约：

1. ``_evaluate_skill_tool_deny`` 按真实 async ``evaluate_global_policy_directly``
   裁决（同步调用得到协程会被 ``except`` 吃掉、带 key 时 skill_tool 全被挡的
   回归，见检视意见「逻辑问题 1」）；
2. ``_published_config`` / ``_published_workspace_root`` 兼容 manager 返回的
   ``MappingProxyType``（``isinstance(cfg, dict)`` 判断失败会丢配置、丢工作区根）。
"""

from __future__ import annotations

import pytest

from agent_shield.tool_permission import get_permission_manager
from openjiuwen.harness.rails.skills.skill_authorization_rail import (
    SkillAuthorizationRail,
    _POLICY_EVALUATION_FAILED,
)

_GATE_KEY = "skill_gate_policy_test"


@pytest.fixture
def gate_key():
    yield _GATE_KEY
    manager = get_permission_manager()
    if manager.has_config(_GATE_KEY):
        manager.remove_config(_GATE_KEY)


@pytest.mark.asyncio
async def test_gate_deny_precheck_reads_published_manager_key(gate_key):
    """带 permission_key 时走 manager async 判定：skill_tool 被 deny 策略挡下。"""
    manager = get_permission_manager()
    manager.update_config({"tools": {"skill_tool": "deny"}}, gate_key)
    rail = SkillAuthorizationRail(permission_key=gate_key)

    deny_rule = await rail._evaluate_skill_tool_deny({"skill_name": "probe"})

    assert deny_rule is not None
    assert deny_rule is not _POLICY_EVALUATION_FAILED


@pytest.mark.asyncio
async def test_gate_deny_precheck_passes_when_policy_has_no_opinion(gate_key):
    """策略不含 skill_tool 判定时门禁放行（返回 None，不按失败处理）。"""
    manager = get_permission_manager()
    manager.update_config({"tools": {"bash": "ask"}}, gate_key)
    rail = SkillAuthorizationRail(permission_key=gate_key)

    deny_rule = await rail._evaluate_skill_tool_deny({"skill_name": "probe"})

    assert deny_rule is None


@pytest.mark.asyncio
async def test_gate_deny_precheck_survives_unregistered_key(gate_key):
    """key 未发布时按策略评估失败处理（fail-closed），不再把协程当结果。"""
    rail = SkillAuthorizationRail(permission_key=gate_key)

    deny_rule = await rail._evaluate_skill_tool_deny({"skill_name": "probe"})

    assert deny_rule is _POLICY_EVALUATION_FAILED


def test_published_config_accepts_manager_mapping_proxy(gate_key):
    """manager ``get_config`` 返回 MappingProxyType 仍被读出（不再 isinstance dict 丢弃）。"""
    manager = get_permission_manager()
    manager.update_config(
        {"enabled": True, "runtime": {"workspace_root": "/tmp/ws"}}, gate_key
    )
    rail = SkillAuthorizationRail(permission_key=gate_key)

    cfg = rail._published_config()

    assert isinstance(cfg, dict)
    assert cfg["enabled"] is True
    assert rail._published_workspace_root() == "/tmp/ws"


class _AsyncDenyEngine:
    """engine 注入路径的 async 契约适配（过渡期路径）。"""

    def __init__(self, level, rule=None) -> None:
        self._level = level
        self._rule = rule

    async def evaluate_global_policy_directly(self, tool_name, tool_args):
        return (self._level, self._rule)


@pytest.mark.asyncio
async def test_engine_injection_path_is_awaited():
    """engine 注入路径同样按 async 契约 await（同步 stub 会得到协程被吃掉）。"""
    from agent_shield.tool_permission import PermissionLevel

    rail = SkillAuthorizationRail(engine=_AsyncDenyEngine(PermissionLevel.DENY, "tools.skill_tool"))

    deny_rule = await rail._evaluate_skill_tool_deny({"skill_name": "probe"})

    assert deny_rule == "tools.skill_tool"


@pytest.mark.asyncio
async def test_engine_injection_path_none_passes():
    from agent_shield.tool_permission import PermissionLevel

    rail = SkillAuthorizationRail(engine=_AsyncDenyEngine(PermissionLevel.ALLOW))

    deny_rule = await rail._evaluate_skill_tool_deny({"skill_name": "probe"})

    assert deny_rule is None
