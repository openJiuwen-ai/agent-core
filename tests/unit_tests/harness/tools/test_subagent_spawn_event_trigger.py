# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""The runtime spawn tool drives the public ``agent.spawn`` event once."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from openjiuwen.core.events import OPS_BUILD_EVENT_TYPE, Event, ExtensionEventBus
from openjiuwen.core.runner import Runner
from openjiuwen.core.session.agent import Session
from openjiuwen.core.foundation.tool import ToolCard
from openjiuwen.harness.subagent_runtime.models import SpawnResult, SubagentStatus
from openjiuwen.harness.tools.subagent.subagent_tools import SubagentSpawnTool


@pytest.mark.asyncio
async def test_spawn_tool_uses_event_bus_and_preserves_host_spawn_context() -> None:
    bus = ExtensionEventBus()
    await bus.trigger(Event(OPS_BUILD_EVENT_TYPE, None))
    previous_bus = Runner.get_extension_bus()
    Runner.set_extension_bus(bus)

    session = Session(session_id="spawn-tool-session")
    result = SpawnResult(
        subagent_id="parent_sub_explore",
        task_id="task-1",
        status=SubagentStatus.pending_init(),
    )
    control = SimpleNamespace(
        spawn=AsyncMock(return_value=result),
        emit_status_update=AsyncMock(),
    )
    tool = SubagentSpawnTool(
        card=ToolCard(id="spawn_event", name="subagent_spawn", description="test"),
        parent_agent=SimpleNamespace(),
    )

    try:
        assert Runner.get_extension_bus() is bus
        with patch(
            "openjiuwen.harness.tools.subagent.subagent_tools._runtime_call",
            return_value=(control, "caller-1", 2, "main", tool),
        ):
            output = await tool.invoke(
                {
                    "subagent_type": "explore_agent",
                    "task_description": "inspect the repository",
                    "display_name": "Explorer",
                    "role": "researcher",
                },
                session=session,
            )
    finally:
        Runner.set_extension_bus(previous_bus)

    assert output.success
    assert output.data["subagent_id"] == result.subagent_id
    assert output.data["task_id"] == result.task_id
    assert output.data["status"] == result.status.kind.value
    control.spawn.assert_awaited_once()
    kwargs = control.spawn.await_args.kwargs
    assert kwargs["create_options"] is not None
    assert kwargs["caller_id"] == "caller-1"
    assert kwargs["caller_depth"] == 2
    assert kwargs["caller_kind"] == "main"
    assert kwargs["caller_session_id"] == session.get_session_id()
    control.emit_status_update.assert_awaited_once_with(
        result.subagent_id,
        session=session,
    )
