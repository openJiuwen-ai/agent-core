# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Parent/child registration and delegation deadlines share one configuration."""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.llm import ToolCall
from openjiuwen.core.foundation.tool import ToolCard
from openjiuwen.core.foundation.tool.timeout import SubagentTimeouts
from openjiuwen.core.runner import Runner
from openjiuwen.core.single_agent import AgentCard
from openjiuwen.core.single_agent import ability_manager as am
from openjiuwen.core.single_agent.ability_manager import AbilityManager
from openjiuwen.harness import DeepAgent, create_deep_agent
from openjiuwen.harness.rails.memory.memory_rail import MemoryRail
from openjiuwen.harness.rails.progressive_tool_rail import ProgressiveToolRail
from openjiuwen.harness.rails.skills.skill_use_rail import SkillUseRail
from openjiuwen.harness.schema.config import DeepAgentConfig, SubAgentConfig
from openjiuwen.harness.tools.subagent.subagent_tools import SubagentWaitTool
from openjiuwen.harness.tools.subagent.task_tool import TaskTool, create_task_tool
from tests.unit_tests.harness.test_deep_agent import _create_dummy_model
from tests.unit_tests.harness.subagent_runtime.test_session_manager import (
    MockParentAgent, _manager, _patch_create_session,
)
from tests.unit_tests.harness.subagent_runtime.test_instance import MockAgent
from openjiuwen.harness.subagent_runtime.models import SubagentStatusKind, UserInputOp


@pytest.mark.parametrize("prebuilt", [False, True])
def test_created_child_uses_parent_tool_overrides(tmp_path, prebuilt):
    source = ToolCard(id="probe", name="probe", call_timeout=20)
    child_args = dict(
        model=_create_dummy_model(), card=AgentCard(name="worker"), tools=[source],
        enable_sys_operation=False, enable_task_planning=False, add_general_purpose_agent=False,
        workspace=str(tmp_path / "worker"),
    )
    child = (
        create_deep_agent(**child_args) if prebuilt else
        SubAgentConfig(agent_card=AgentCard(name="worker"), system_prompt="test", tools=[source])
    )
    parent = create_deep_agent(
        **{**child_args, "card": AgentCard(name="parent"), "workspace": str(tmp_path / "parent")},
        subagents=[child], tool_call_timeouts={"tools": {"probe": 0.05}},
        subagent_timeouts={"worker": {"task_timeout_s": 0.2}},
    )
    built = parent.create_subagent("worker", "child-session")
    assert parent.ability_manager.get("probe") is source
    assert built.ability_manager.get("probe") is source
    assert parent.ability_manager.get_tool_timeout_card(source).call_timeout == 0.05
    assert built.ability_manager.get_tool_timeout_card(source).call_timeout == 0.05
    assert source.call_timeout == 20
    assert built.deep_config.subagent_timeouts["worker"].task_timeout_s == 0.2


def test_unconfigured_prebuilt_child_can_be_reused(tmp_path):
    child = DeepAgent(AgentCard(name="worker"))
    source = ToolCard(id="probe", name="probe", call_timeout=20)
    child.ability_manager.add(source)
    parent = create_deep_agent(
        model=_create_dummy_model(), card=AgentCard(name="parent"), subagents=[child],
        enable_sys_operation=False, enable_task_planning=False, add_general_purpose_agent=False,
        workspace=str(tmp_path), tool_call_timeouts={"tools": {"probe": 0.05}},
    )
    assert parent.create_subagent("worker", "child-session") is child
    assert child.deep_config is None
    assert child.ability_manager.get("probe") is source
    assert child.ability_manager.get_tool_timeout_card(source).call_timeout == 0.05


def test_unconfigured_parent_reports_missing_subagent():
    parent = DeepAgent(AgentCard(name="parent"))
    with pytest.raises(BaseError, match="Subagent spec not found"):
        parent.create_subagent("worker", "child-session")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["progressive", "skills", "memory"])
async def test_timeout_overrides_preserve_rail_ownership_on_hot_reload(tmp_path, kind):
    if kind == "progressive":
        rail = ProgressiveToolRail(DeepAgentConfig())
        tool_name = "tool_search"
    elif kind == "skills":
        rail = SkillUseRail(skills_dir=str(tmp_path), include_tools=False)
        tool_name = "list_skill"
    else:
        rail = MemoryRail(embedding_config=None)
        tool_name = "memory_search"
    await Runner.start()
    agent = None
    try:
        agent = create_deep_agent(
            model=_create_dummy_model(), card=AgentCard(name=f"timeout-{kind}"), rails=[rail],
            enable_sys_operation=False, enable_task_planning=False, add_general_purpose_agent=False,
            auto_create_workspace=False, workspace=str(tmp_path),
            tool_call_timeouts={"tools": {tool_name: 0.05}},
        )
        await agent.ensure_initialized()
        card = agent.ability_manager.get(tool_name)
        assert card is not None
        resource = Runner.resource_mgr.get_tool(tool_id=card.id)
        assert resource is not None
        assert resource.card is card
        assert agent.ability_manager.get_tool_timeout_card(card).call_timeout == 0.05
        agent.ability_manager.set_tool_call_timeouts({"tools": {tool_name: 0.1}})
        assert agent.ability_manager.get(tool_name) is card
        agent.configure(replace(agent.deep_config, rails=None))
        await agent.ensure_initialized()
        assert agent.ability_manager.get(tool_name) is None
        assert Runner.resource_mgr.get_tool(tool_id=card.id) is None
    finally:
        if agent is not None:
            agent.ability_manager.teardown_tools()
        await Runner.stop()


def test_task_deadline_selects_type_and_preserves_default():
    parent = SimpleNamespace(deep_config=DeepAgentConfig(subagent_timeouts={
        "quick": {"task_timeout_s": 0.05}, "long": {"task_timeout_s": 1200},
        "uncapped": {"task_timeout_s": None}, "turn_only": {"turn_timeout_s": 1},
    }))
    task = create_task_tool(parent_agent=parent, available_agents="quick,long")[0]
    assert task.card.call_timeout == 720
    for name, expected in [("quick", 0.05), ("long", 1200), ("uncapped", 3600), ("turn_only", 720)]:
        assert task.get_call_timeout({"subagent_type": name}, default_timeout=720) == expected
    assert SubagentTimeouts().model_fields_set == set()
    assert SubagentTimeouts(task_timeout_s=None).model_fields_set == {"task_timeout_s"}


@pytest.mark.asyncio
@pytest.mark.parametrize("configured,expected", [(7200, 7200), (None, 3600)])
async def test_task_type_budget_reaches_dispatch_without_clamping_positive_values(monkeypatch, configured, expected):
    monkeypatch.setattr(am, "MAX_TOOL_CALL_TIMEOUT_HARD_LIMIT", 3600)
    parent = SimpleNamespace(deep_config=DeepAgentConfig(subagent_timeouts={
        "worker": {"task_timeout_s": configured},
    }))
    task = create_task_tool(parent_agent=parent, available_agents="worker")[0]
    budgets = []
    original_fail_after = am.anyio.fail_after

    def record_budget(delay, *args, **kwargs):
        budgets.append(delay)
        return original_fail_after(delay, *args, **kwargs)

    async def completed(inputs, **kwargs):
        return "child completed"

    monkeypatch.setattr(task, "invoke", completed)
    monkeypatch.setattr(am.anyio, "fail_after", record_budget)
    manager = AbilityManager()
    await Runner.start()
    try:
        manager.add_ability(task.card, task)
        call = ToolCall(id="task-budget", type="function", name="task_tool",
                        arguments=json.dumps({"subagent_type": "worker"}))
        result, _ = await manager._execute_single_tool_call(call, session=None)
        assert result == "child completed"
        assert budgets == [expected]
    finally:
        manager.remove_ability("task_tool")
        await Runner.stop()


def test_cua_resumable_result_precedes_exempt_tool_hard_limit():
    parent = SimpleNamespace(deep_config=DeepAgentConfig(subagent_timeouts={
        "cua_agent": {"task_timeout_s": 6000},
    }))
    task = TaskTool(ToolCard(name="task_tool", call_timeout=None), parent)
    assert task._cua_delegation_budget_s() == 3580


def test_cua_resumable_result_uses_parent_timeout_override():
    manager = AbilityManager()
    manager.set_tool_call_timeouts({"tools": {"task_tool": None}})
    parent = SimpleNamespace(ability_manager=manager, deep_config=DeepAgentConfig(subagent_timeouts={
        "cua_agent": {"task_timeout_s": 6000},
    }))
    task = TaskTool(ToolCard(name="task_tool", call_timeout=720), parent)
    manager.add(task.card)
    assert manager.get("task_tool") is task.card
    assert task._cua_delegation_budget_s() == 3580


@pytest.mark.parametrize("inputs,expected", [
    ({}, 2410), ({"timeout_ms": 1}, 20),
    ({"timeout_ms": 3600000}, 3610), ({"timeout_ms": 9999999}, 3610),
    ({"timeout_ms": "bad"}, 2400),
])
def test_wait_deadline_covers_normalized_wait_and_return(inputs, expected):
    tool = SubagentWaitTool(ToolCard(name="subagent_wait"), SimpleNamespace())
    assert tool.get_call_timeout(inputs, default_timeout=2400) == expected


@pytest.mark.asyncio
async def test_configured_turn_timeout_marks_child_failed():
    child = MockAgent(delay_s=1)
    parent = MockParentAgent(subagent=child)
    parent.deep_config = DeepAgentConfig(subagent_timeouts={"worker": {"turn_timeout_s": 0.03}})
    manager = _manager(parent=parent)
    with _patch_create_session():
        instance = await manager.create(
            subagent_type="worker", subagent_id="timed-child", parent_session_id="parent",
            display_name="Worker", role="test",
        )
    try:
        await instance.enqueue(UserInputOp(query="slow", task_id="timeout-turn"))
        async with asyncio.timeout(2):
            while instance.agent_status().kind is not SubagentStatusKind.ERRORED:
                await asyncio.sleep(0.01)
        assert instance.agent_status().error_code == "TIMEOUT"
        assert child.active_streams == 0
    finally:
        await manager.remove("timed-child")
