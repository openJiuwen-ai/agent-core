# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Browser factory, registry dispatch and task cleanup share one runtime owner."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from openjiuwen.core.events import OPS_BUILD_EVENT_TYPE, Event, ExtensionEventBus
from openjiuwen.core.foundation.llm import ToolCall
from openjiuwen.core.foundation.llm.model import Model
from openjiuwen.core.foundation.tool import McpServerConfig
from openjiuwen.core.runner import Runner
from openjiuwen.core.session.agent import create_agent_session
from openjiuwen.harness.subagent_lifecycle import cleanup_subagent_task_resources, prepare_subagent_task_resources
from openjiuwen.harness.subagents.browser_agent import create_browser_agent
from openjiuwen.harness.tools.browser_move.playwright_runtime.config import BrowserRunGuardrails, RuntimeSettings
from openjiuwen.harness.tools.browser_move.playwright_runtime.runtime import BrowserAgentRuntime
from openjiuwen.harness.tools.browser_move.playwright_runtime.service import BrowserService


@pytest.fixture
def browser_factory(monkeypatch, tmp_path):
    """Replace external MCP/page I/O, retaining real factory, tools and lifecycle."""
    agents = []
    registrations = []
    removals = []

    async def register(config, **kwargs):
        registrations.append(config.server_id)

    async def remove(server_id, **kwargs):
        removals.append(server_id)

    async def page_result(runtime, **kwargs):
        await runtime.ensure_runtime_ready()
        return {"ok": True, "owner": runtime._service.mcp_cfg.server_id}

    monkeypatch.setattr(Runner, "start", AsyncMock())
    monkeypatch.setattr(Runner.resource_mgr, "add_mcp_server", register)
    monkeypatch.setattr(Runner.resource_mgr, "remove_mcp_server", remove)
    monkeypatch.setattr(BrowserService, "_validate_mcp_command", lambda self: "node")
    monkeypatch.setattr(BrowserService, "_ensure_managed_driver_started", AsyncMock(return_value=False))
    monkeypatch.setattr(BrowserService, "_ensure_screenshots_dir", lambda self: None)
    monkeypatch.setattr(BrowserAgentRuntime, "probe_cards", page_result)
    monkeypatch.setattr(BrowserAgentRuntime, "batch_interact", page_result)

    def create(member, **kwargs):
        settings = RuntimeSettings(
            provider="openai", api_key="test-key", api_base="https://example.invalid/v1", model_name="test",
            mcp_cfg=McpServerConfig(
                server_id=f"ownership-{member}", server_name="playwright", client_type="stdio",
                server_path="stdio://playwright", params={"cwd": str(tmp_path)},
            ),
            guardrails=BrowserRunGuardrails(),
        )
        agent = create_browser_agent(
            MagicMock(spec=Model), settings=settings, workspace=str(tmp_path / member),
            auto_create_workspace=False, enable_sys_operation=False, enable_read_image_multimodal=False,
            **kwargs,
        )
        agents.append(agent)
        card = agent.ability_manager.get("browser_probe_cards")
        tool = Runner.resource_mgr.get_tool(card.id) if card else next(
            item for item in agent._pending_tool_registrations if item.card.name == "browser_probe_cards"
        )
        return agent, tool._runtime

    yield create, registrations, removals
    for agent in agents:
        agent.ability_manager.teardown_tools()


async def dispatch(agent, name):
    arguments = {"steps": [{"op": "click", "target_id": "observed-target"}]} if name == "browser_batch_interact" else {}
    call = ToolCall(id=f"test-{uuid4().hex}", type="function", name=name, arguments=json.dumps(arguments))
    result, _message = await agent.ability_manager._execute_single_tool_call(
        call, create_agent_session(session_id=f"ownership-{uuid4().hex}"),
    )
    assert result.success is True
    return result.data["owner"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_second", [False, True])
async def test_finished_member_is_not_restarted_by_other_members_tools(browser_factory, cancel_second):
    create, registrations, removals = browser_factory
    first, first_runtime = create("A")
    second, second_runtime = create("B")
    assert first.card.id == second.card.id == "openjiuwen.browser_agent"
    for name in ["browser_probe_cards", "browser_probe_interactives", "browser_batch_interact", "browser_phase"]:
        assert first.ability_manager.get(name).id != second.ability_manager.get(name).id
    ready = asyncio.Event()
    finish = asyncio.Event()

    async def second_task():
        await prepare_subagent_task_resources(second)
        try:
            assert await dispatch(second, "browser_probe_cards") == "ownership-B"
            ready.set()
            await finish.wait()
        finally:
            await cleanup_subagent_task_resources(second)

    task = asyncio.create_task(second_task())
    await prepare_subagent_task_resources(first)
    try:
        await asyncio.wait_for(ready.wait(), timeout=5)
        assert await dispatch(first, "browser_probe_cards") == "ownership-A"
        if cancel_second:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            finish.set()
            await task
        assert second_runtime._service._heartbeat_task is None
        assert not second_runtime.task_resources_acquired
        assert Runner.resource_mgr.get_tool(second.ability_manager.get("browser_probe_cards").id) is None
        assert await dispatch(first, "browser_probe_cards") == "ownership-A"
        assert await dispatch(first, "browser_batch_interact") == "ownership-A"
        assert registrations.count("ownership-B") == 1
        assert removals == ["ownership-B"]
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await cleanup_subagent_task_resources(first)
    assert first_runtime._service._heartbeat_task is None
    assert not first_runtime.task_resources_acquired
    assert Runner.resource_mgr.get_tool(first.ability_manager.get("browser_probe_cards").id) is None
    assert removals == ["ownership-B", "ownership-A"]
    # The same instance can also reacquire its helpers through the existing hook.
    await prepare_subagent_task_resources(first)
    try:
        assert await dispatch(first, "browser_probe_cards") == "ownership-A"
    finally:
        await cleanup_subagent_task_resources(first)
    # A same-conversation reconstruction preserves checkpoint identity, not tool ownership.
    resumed, resumed_runtime = create("A")
    assert resumed.card.id == first.card.id
    first.ability_manager.teardown_tools()
    await prepare_subagent_task_resources(resumed)
    try:
        assert await dispatch(resumed, "browser_probe_cards") == "ownership-A"
    finally:
        await cleanup_subagent_task_resources(resumed)
    assert resumed_runtime._service._heartbeat_task is None
    assert registrations.count("ownership-A") == removals.count("ownership-A") == 3


def test_explicit_tool_owner_is_preserved(browser_factory):
    create, _registrations, _removals = browser_factory
    agent, _runtime = create("explicit", tool_owner_id="host-owned-browser")
    assert agent.ability_manager.get("browser_probe_cards").id == "browser_probe_cards_host-owned-browser"
    assert agent.card.id == "openjiuwen.browser_agent"


@pytest.mark.asyncio
async def test_prepare_does_not_bypass_event_registration(browser_factory):
    create, _registrations, _removals = browser_factory
    bus = ExtensionEventBus()
    await bus.trigger(Event(OPS_BUILD_EVENT_TYPE, None))
    agent, runtime = create("event", tool_registration_mode="event", extension_bus=bus)
    pending = list(agent._pending_tool_registrations)
    try:
        await prepare_subagent_task_resources(agent)
        assert agent.ability_manager.get("browser_probe_cards") is None
        assert agent._pending_tool_registrations == pending

        await agent._flush_tool_registrations()
        assert not agent._pending_tool_registrations
        assert await dispatch(agent, "browser_probe_cards") == "ownership-event"
        await cleanup_subagent_task_resources(agent)
        card = agent.ability_manager.get("browser_probe_cards")
        assert Runner.resource_mgr.get_tool(card.id) is None

        await prepare_subagent_task_resources(agent)
        assert not agent._pending_tool_registrations
        assert await dispatch(agent, "browser_probe_cards") == "ownership-event"
    finally:
        await cleanup_subagent_task_resources(agent)
    assert runtime._service._heartbeat_task is None


@pytest.mark.asyncio
async def test_prepare_keeps_existing_tools_and_does_not_readd_removed_abilities(browser_factory, monkeypatch):
    create, _registrations, _removals = browser_factory
    agent, _runtime = create("registered")
    register = MagicMock(wraps=agent.ability_manager.add_ability)
    monkeypatch.setattr(agent.ability_manager, "add_ability", register)
    try:
        await prepare_subagent_task_resources(agent)
        register.assert_not_called()
        await cleanup_subagent_task_resources(agent)
        agent.ability_manager.remove_ability("browser_probe_cards")
        await prepare_subagent_task_resources(agent)
        assert agent.ability_manager.get("browser_probe_cards") is None
        assert agent.ability_manager.get("browser_batch_interact") is not None
        assert await dispatch(agent, "browser_batch_interact") == "ownership-registered"
    finally:
        await cleanup_subagent_task_resources(agent)
