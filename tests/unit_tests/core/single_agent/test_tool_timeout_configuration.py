# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Explicit timeout configuration exercised through real tool dispatch."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from openjiuwen.core.foundation.llm import ToolCall
from openjiuwen.core.foundation.tool import LocalFunction, MCPTool, McpToolCard, ToolCard, tool
from openjiuwen.core.foundation.tool.mcp.base import mcp_model_tool_name
from openjiuwen.core.foundation.tool.timeout import ToolCallTimeouts
from openjiuwen.core.runner import Runner
from openjiuwen.core.single_agent import ability_manager as am
from openjiuwen.core.single_agent.ability_manager import AbilityExecutionError, AbilityManager


def _call(name, args=None):
    return ToolCall(id="timeout-test", type="function", name=name, arguments=json.dumps(args or {}))


@pytest.mark.parametrize("value", [0, -1, float("nan"), float("inf"), -float("inf")])
def test_invalid_timeouts_fail_at_configuration(value):
    with pytest.raises(ValidationError):
        ToolCard(name="probe", call_timeout=value)
    with pytest.raises(ValidationError):
        ToolCallTimeouts(tools={"probe": value})
    with pytest.raises(ValidationError):
        ToolCallTimeouts(mcp={"server": {"probe": value}})


def test_default_legacy_and_explicit_precedence():
    assert ToolCard(name="probe").call_timeout == am.DEFAULT_TOOL_CALL_TIMEOUT
    legacy = ToolCard(name="probe", properties={"resilience": {"timeout_s": 7}})
    assert AbilityManager._resolve_call_timeout(legacy) == 7
    assert AbilityManager._resolve_call_timeout(ToolCard.model_validate_json(legacy.model_dump_json())) == 7
    restored_default = ToolCard.model_validate_json(ToolCard(name="probe").model_dump_json())
    assert "call_timeout" not in restored_default.model_fields_set
    for value in (0.01, 300, None):
        card = legacy.model_copy(update={"call_timeout": value})
        assert AbilityManager._resolve_call_timeout(card) == value
        assert AbilityManager._resolve_call_timeout(ToolCard.model_validate_json(card.model_dump_json())) == value


@pytest.mark.parametrize("value", [0.05, None])
def test_decorator_preserves_explicit_timeout_when_renaming(value):
    @tool(card=ToolCard(name="old", call_timeout=value), name="renamed")
    async def probe() -> str:
        return "ok"

    assert AbilityManager._resolve_call_timeout(probe.card) == value


def test_registration_overrides_are_isolated_and_can_be_removed():
    source = ToolCard(name="probe", call_timeout=25)
    first, second = AbilityManager(), AbilityManager()
    first.set_tool_call_timeouts({"tools": {"probe": None}})
    second.set_tool_call_timeouts({"tools": {"probe": 0.05}})
    first.add(source)
    second.add(source)
    assert first.get("probe") is source
    assert second.get("probe") is source
    assert first.get_tool_timeout_card(source).call_timeout is None
    assert second.get_tool_timeout_card(source).call_timeout == 0.05
    assert source.call_timeout == 25
    first.set_tool_call_timeouts({})
    assert first.get("probe") is source
    assert first.get_tool_timeout_card(source) is source
    assert second.get_tool_timeout_card(source).call_timeout == 0.05


def test_timeout_cards_follow_reregistration_and_removal():
    manager = AbilityManager()
    manager.set_tool_call_timeouts({"tools": {"probe": 0.05}})
    old = ToolCard(id="probe", name="probe", call_timeout=25)
    new = ToolCard(id="probe", name="probe", call_timeout=40)
    manager.add(old)
    manager.add(new)
    assert manager.get("probe") is new
    assert manager.remove("probe") is new
    manager.set_tool_call_timeouts({})
    manager.add(old)
    assert manager.get("probe") is old
    assert manager.get_tool_timeout_card(old) is old


@pytest.mark.asyncio
@pytest.mark.parametrize("registered", [True, False])
@pytest.mark.parametrize("value", [0.03, None])
async def test_explicit_timeout_cancels_execution_in_both_dispatch_paths(monkeypatch, registered, value):
    monkeypatch.setattr(am, "MAX_TOOL_CALL_TIMEOUT_HARD_LIMIT", 0.04)
    cancelled = asyncio.Event()

    async def hanging():
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    resource = LocalFunction(card=ToolCard(id="probe", name="probe", call_timeout=10), func=hanging)
    # A dynamic hook must not silently expand a configured ordinary-tool cap.
    monkeypatch.setattr(resource, "get_call_timeout", lambda inputs, *, default_timeout: 99)
    manager = AbilityManager()
    manager.set_tool_call_timeouts({"tools": {"probe": value}})
    await Runner.start()
    try:
        if registered:
            manager.add_ability(resource.card, resource)
        else:
            Runner.resource_mgr.add_tool(resource)
        with pytest.raises(AbilityExecutionError, match="timed out"):
            await asyncio.wait_for(manager._execute_single_tool_call(_call("probe"), session=None), 2)
        assert cancelled.is_set()
        assert resource.card.call_timeout == 10
    finally:
        Runner.resource_mgr.remove_tool(tool_id=resource.card.id)
        await Runner.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("registered", [True, False])
async def test_mcp_override_reaches_client_and_keeps_outer_grace(monkeypatch, registered):
    observed = []

    class Client:
        async def call_tool(self, tool_name, arguments, *, timeout):
            observed.append(timeout)
            return "ok"

    name = mcp_model_tool_name("server", "probe")
    card = McpToolCard(id="mcp-probe", name=name, server_name="server")
    resource = MCPTool(Client(), card)
    manager = AbilityManager()
    manager.set_tool_call_timeouts({"mcp": {"server": {"probe": 120}, "other": {"probe": 9}}})
    await Runner.start()
    monkeypatch.setattr(Runner.resource_mgr, "get_tool", lambda **kwargs: resource)
    try:
        if registered:
            manager.add(card)
        await manager._execute_single_tool_call(_call(name), session=None)
        assert observed == [120]
        assert manager._resolve_outer_timeout(resource, 120) == 132
        assert manager._resolve_outer_timeout(resource, 300) == 330
        assert manager._resolve_outer_timeout(resource, 3600, budget_is_hard_limit=True) == 3600
        assert card.call_timeout == am.DEFAULT_TOOL_CALL_TIMEOUT
    finally:
        await Runner.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("configured", [False, True])
async def test_progressive_wrapper_outlives_target_and_relays_its_result(monkeypatch, configured):
    from openjiuwen.harness.tools.tool_discovery.tool_call import ToolCallTool

    monkeypatch.setattr(am, "DEFAULT_TOOL_CALL_TIMEOUT", 0.01)
    manager = AbilityManager()

    async def slow():
        await asyncio.sleep(0.05)
        return "target completed"

    target = LocalFunction(card=ToolCard(id="target", name="target", call_timeout=0.5), func=slow)
    if configured:
        target.card.call_timeout = 0.01
        manager.set_tool_call_timeouts({"tools": {"target": 0.5}})

    async def dispatch(name, args, session, context):
        result, _ = await manager._execute_single_tool_call(_call(name, args), session=session)
        return result

    wrapper = ToolCallTool(dispatch)
    await Runner.start()
    try:
        manager.add_ability(target.card, target)
        manager.add_ability(wrapper.card, wrapper)
        result, _ = await asyncio.wait_for(manager._execute_single_tool_call(
            _call("tool_call", {"name": "target", "args": {}}),
            session=None, callback_context=SimpleNamespace(),
        ), 2)
        assert result.success
        assert result.data["result"] == "target completed"
    finally:
        manager.remove_ability("target")
        manager.remove_ability("tool_call")
        await Runner.stop()


def test_progressive_mcp_budget_includes_transport_cleanup(monkeypatch):
    from openjiuwen.harness.tools.tool_discovery.tool_call import ToolCallTool

    manager = AbilityManager()
    card = McpToolCard(id="remote", name="remote", server_name="s", call_timeout=120)
    manager.add(card)
    target = SimpleNamespace(card=card)
    monkeypatch.setattr(Runner.resource_mgr, "get_tool", lambda **kwargs: target)
    assert manager._resolve_forwarded_timeout(
        ToolCallTool(None), {"name": "remote", "args": {}}, 300, tag=None, session=None,
    ) == 142
