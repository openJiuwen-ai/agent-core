"""A host wraps the real invocation, without altering the unbound SDK path."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from openjiuwen.core.foundation.llm import ToolCall
from openjiuwen.core.foundation.tool import ToolCard
from openjiuwen.core.foundation.tool.execution_context import bind_tool_execution_context, invoke_with_context
from openjiuwen.core.single_agent.ability_manager import AbilityManager


@pytest.mark.asyncio
async def test_unbound_call_preserves_inputs_identity_and_keywords():
    tool = SimpleNamespace(invoke=AsyncMock(return_value="ok"))
    inputs, session = {"tool_call_id": "untrusted"}, object()
    assert await invoke_with_context(tool, inputs, session=session, tool_call_id="actual", tool_name="bash") == "ok"
    tool.invoke.assert_awaited_once_with(inputs, session=session, tool_call_id="actual")


@pytest.mark.asyncio
async def test_context_survives_child_tasks_and_cleans_up_on_error():
    events: list[object] = []

    @asynccontextmanager
    async def factory(**identity):
        events.append(identity)
        try:
            yield
        finally:
            events.append("closed")

    tool = SimpleNamespace(invoke=AsyncMock(side_effect=ValueError("tool error")))
    with bind_tool_execution_context(factory):
        with pytest.raises(ValueError, match="tool error"):
            await asyncio.create_task(invoke_with_context(tool, {}, session="s", tool_call_id="c", tool_name="bash"))
    assert events == [{"tool_name": "bash", "inputs": {}, "session": "s", "tool_call_id": "c"}, "closed"]
    tool.invoke = AsyncMock(return_value="normal")
    assert await invoke_with_context(tool, {}, session="s", tool_call_id="next", tool_name="bash") == "normal"
    assert len(events) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("registered_card", [True, False])
async def test_ability_manager_binds_actual_identity_on_both_tool_paths(registered_card):
    card = ToolCard(id="bash", name="bash", description="test shell")
    tool = SimpleNamespace(card=card, invoke=AsyncMock(return_value="ok"))
    manager = AbilityManager(owner_id="execution-context-test")
    manager._tool_instances["bash"] = tool
    if registered_card:
        manager._tools["bash"] = card
    call = ToolCall(
        id="actual-call",
        type="function",
        name="bash",
        arguments='{"command":"echo safe","tool_call_id":"model-forged"}',
    )
    identities = []

    @asynccontextmanager
    async def factory(**identity):
        identities.append(identity)
        yield

    with bind_tool_execution_context(factory):
        session = object()
        result, _message = await manager._execute_single_tool_call(call, session=session)

    assert result == "ok"
    assert identities == [
        {
            "tool_name": "bash",
            "inputs": {"command": "echo safe", "tool_call_id": "model-forged"},
            "session": session,
            "tool_call_id": "actual-call",
        }
    ]
    assert identities[0]["session"] is session
