# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""DeepAgent 多实例权限登记隔离：实例级 key 互不覆盖、uninit 各自清理。

``_queue_pending_rails`` 构造 ``PermissionInterruptRail`` 时必须传实例级
``permission_key``（``default/agent:<instance_id>``）。此前缺省共享 manager 的
``default`` 槽：后构造实例的 ``update_config`` 会整份替换仍在运行实例的策略，
且 ``default`` 槽不随 uninit 清理，导致已销毁实例的配置残留。契约：

- 两个实例各自发布到独立 key，互不覆盖，``default`` 槽不被写入；
- 一个实例的 rail uninit 后仅移除自身 key，另一实例的登记与判定不受影响；
- 同实例热重载沿用同一实例级 key，配置原地替换。
"""

from __future__ import annotations

import uuid

import pytest
from agent_shield.tool_permission import PermissionLevel, get_permission_manager

from openjiuwen.core.foundation.llm import ModelClientConfig, ModelRequestConfig
from openjiuwen.core.foundation.llm.model import Model
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.harness.factory import create_deep_agent
from openjiuwen.harness.rails.security.tool_security_rail import PermissionInterruptRail
from openjiuwen.harness.schema.config import DeepAgentConfig
from openjiuwen.harness.security.permission_key import DEFAULT_KEY


def _fake_model() -> Model:
    return Model(
        model_client_config=ModelClientConfig(
            client_provider="OpenAI",
            api_key="sk-fake-permission-key-isolation",
            api_base="https://api.openai.com/v1",
            verify_ssl=False,
        ),
        model_config=ModelRequestConfig(model="fake-permission-key-isolation"),
    )


def _permissions(tool_policy: dict) -> dict:
    return {
        "enabled": True,
        "defaults": {"*": "allow"},
        "tools": tool_policy,
    }


def _build_agent(name: str, tool_policy: dict) -> object:
    return create_deep_agent(
        model=_fake_model(),
        card=AgentCard(id=f"{name}_{uuid.uuid4().hex[:8]}", name=name),
        permissions=_permissions(tool_policy),
        enable_task_loop=False,
        enable_security_rail=False,
        enable_model_anomaly_detection_rail=False,
        enable_sys_operation=False,
        system_prompt="permission key isolation fixture",
    )


def _pending_permission_rail(agent: object) -> PermissionInterruptRail:
    rails = agent.find_pending_rails_by_type(PermissionInterruptRail)
    assert len(rails) == 1
    return rails[0]


class _ManagerGuard:
    """快照 ``default`` 槽并跟踪本次发布的实例 key，测试后恢复/清理。"""

    def __init__(self) -> None:
        self.manager = get_permission_manager()
        self._had_default = self.manager.has_config(DEFAULT_KEY)
        self._default_snapshot = (
            dict(self.manager.get_config(DEFAULT_KEY)) if self._had_default else None
        )
        self._published_keys: list[str] = []

    def track(self, key: str) -> str:
        self._published_keys.append(key)
        return key

    def assert_default_untouched(self) -> None:
        if self._had_default:
            assert dict(self.manager.get_config(DEFAULT_KEY)) == self._default_snapshot
        else:
            assert not self.manager.has_config(DEFAULT_KEY)

    def cleanup(self) -> None:
        for key in self._published_keys:
            self.manager.remove_config(key)
        if self._had_default:
            self.manager.update_config(self._default_snapshot, DEFAULT_KEY)


@pytest.fixture
def permission_manager_guard() -> object:
    guard = _ManagerGuard()
    yield guard
    guard.cleanup()


def test_two_agents_register_isolated_permission_keys(permission_manager_guard) -> None:
    """不同 permissions 配置的两个实例各发各的 key，default 槽不被写入。"""
    guard = permission_manager_guard
    agent_a = _build_agent("perm_iso_a", {"doc_tool": "deny"})
    agent_b = _build_agent("perm_iso_b", {"doc_tool": "ask"})

    key_a = guard.track(_pending_permission_rail(agent_a).permission_key)
    key_b = guard.track(_pending_permission_rail(agent_b).permission_key)

    assert key_a != key_b
    assert key_a.startswith(f"{DEFAULT_KEY}/agent:")
    assert key_b.startswith(f"{DEFAULT_KEY}/agent:")
    assert dict(guard.manager.get_config(key_a)["tools"]) == {"doc_tool": "deny"}
    assert dict(guard.manager.get_config(key_b)["tools"]) == {"doc_tool": "ask"}
    guard.assert_default_untouched()


@pytest.mark.asyncio
async def test_uninit_removes_only_own_instance_key(permission_manager_guard) -> None:
    """实例 A 的 rail uninit 后仅移除自身 key，实例 B 的登记与判定不受影响。"""
    guard = permission_manager_guard
    agent_a = _build_agent("perm_iso_uninit_a", {"doc_tool": "deny"})
    agent_b = _build_agent("perm_iso_uninit_b", {"doc_tool": "deny"})
    rail_a = _pending_permission_rail(agent_a)
    rail_b = _pending_permission_rail(agent_b)
    key_a = guard.track(rail_a.permission_key)
    key_b = guard.track(rail_b.permission_key)
    assert guard.manager.has_config(key_a)
    assert guard.manager.has_config(key_b)

    rail_a.init(agent_a)
    rail_a.uninit(agent_a)

    assert not guard.manager.has_config(key_a)
    assert guard.manager.has_config(key_b)
    result = await guard.manager.check_permission("doc_tool", {}, key_b)
    assert result.permission == PermissionLevel.DENY
    guard.assert_default_untouched()


def test_hot_reconfigure_reuses_instance_key(permission_manager_guard) -> None:
    """同实例再次 configure 沿用同一实例级 key，配置原地替换。"""
    guard = permission_manager_guard
    agent = _build_agent("perm_iso_hot", {"doc_tool": "deny"})
    first_key = guard.track(_pending_permission_rail(agent).permission_key)

    agent.configure(
        DeepAgentConfig(card=agent.card, permissions=_permissions({"doc_tool": "ask"}))
    )

    rail = _pending_permission_rail(agent)
    assert rail.permission_key == first_key
    assert dict(guard.manager.get_config(first_key)["tools"]) == {"doc_tool": "ask"}
    guard.assert_default_untouched()
