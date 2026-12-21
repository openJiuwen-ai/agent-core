# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Lifecycle aclose / round-end cleanup regressions for issue#5240 (!3890 review)."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from openjiuwen.agent_teams.harness.control import _CmdStop
from openjiuwen.agent_teams.harness.native_harness import NativeHarness
from openjiuwen.agent_teams.harness.state import HarnessInternalState, HarnessState
from openjiuwen.core.controller.base import ControllerConfig
from openjiuwen.core.controller.modules.task_manager import TaskManager
from openjiuwen.core.controller.modules.task_scheduler import TaskScheduler
from openjiuwen.core.runner.resources_manager.base import Error
from openjiuwen.core.session.agent import Session
from openjiuwen.core.single_agent.ability_manager import AbilityManager
from openjiuwen.core.single_agent.base import BaseAgent
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.extensions.observability.span_context import (
    advance_context_window,
    begin_trajectory_execution,
    current_context_window_messages,
    finish_trajectory_execution,
    is_trajectory_execution_active,
    trajectory_producer,
)
from openjiuwen.harness.deep_agent import DeepAgent
from openjiuwen.harness.schema.config import DeepAgentConfig


@pytest.mark.asyncio
async def test_deep_agent_aclose_stops_before_clearing_registrations() -> None:
    """Permanent teardown must stop loops before yanking tools/callbacks."""
    order: list[str] = []

    with patch(
        "openjiuwen.harness.deep_agent.schedule_image_support_probe",
        MagicMock(),
    ):
        agent = DeepAgent(AgentCard(name="deep", description="test")).configure(
            DeepAgentConfig(enable_task_loop=False)
        )

    async def _stop() -> None:
        order.append("stop")

    async def _super_aclose(_self) -> None:
        order.append("super_aclose")

    async def _release(*_args, **_kwargs) -> None:
        order.append("subagents")

    agent.stop = AsyncMock(side_effect=_stop)  # type: ignore[method-assign]
    agent._react_agent = None
    agent._loop_controller = None
    agent._controller = None

    with (
        patch.object(BaseAgent, "aclose", _super_aclose),
        patch(
            "openjiuwen.harness.tools.subagent._control_registry.release_all_subagent_controls",
            _release,
        ),
    ):
        await agent.aclose()

    assert order[:2] == ["stop", "super_aclose"]
    assert "subagents" in order


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_case", ["normal", "cancelled", "failed", "terminated", "queued_round"])
async def test_native_harness_stop_releases_window_after_supervisor(stop_case: str) -> None:
    """Release the original window even if Stop's waiter or final cleanup fails."""
    parent_clear = AsyncMock()
    react_clear = AsyncMock()
    stop_requested = asyncio.Event()
    teardown_started = asyncio.Event()
    allow_teardown = asyncio.Event()
    if stop_case != "cancelled":
        allow_teardown.set()
    execution = begin_trajectory_execution("sess-lifecycle", "main")
    key = {"session_id": execution.session_id, "subject_id": execution.subject_id}

    async def _ack_stop(cmd: _CmdStop) -> None:
        stop_requested.set()
        if stop_case != "queued_round":
            cmd.ack.set_result(None)

    async def _done_supervisor() -> None:
        await stop_requested.wait()
        if stop_case == "queued_round":
            finish_trajectory_execution(execution)
            queued_execution = begin_trajectory_execution(*execution.key)
            harness._interaction_trajectory_execution = queued_execution
            with trajectory_producer(queued_execution):
                assert advance_context_window(
                    **key, window_id="queued-round", messages=[{"message_id": "user"}]
                ) is not None
        harness._st.phase = HarnessState.TERMINATED

    async def _unregister_namespace(_namespace: str) -> None:
        teardown_started.set()
        await allow_teardown.wait()
        if stop_case == "failed":
            raise RuntimeError("teardown failed")

    harness = object.__new__(NativeHarness)
    harness._interaction_trajectory_execution = execution
    harness._native_stop_task = None
    harness._st = HarnessInternalState()
    harness._st.phase = HarnessState.IDLE
    harness._async_tool_runtime = None
    harness._control = SimpleNamespace(put=AsyncMock(side_effect=_ack_stop))
    harness._session = None
    harness._owns_session = False
    harness._forwarder_task = None
    harness._events = SimpleNamespace(unregister_namespace=_unregister_namespace)
    harness.ability_manager = SimpleNamespace(teardown_tools=MagicMock())
    harness._agent_callback_manager = SimpleNamespace(clear=parent_clear)
    harness._react_agent = SimpleNamespace(
        agent_callback_manager=SimpleNamespace(clear=react_clear)
    )
    harness._loop_controller = None
    harness._bound_session_id = "sess-lifecycle"
    harness._st.supervisor_task = asyncio.create_task(_done_supervisor())

    try:
        with trajectory_producer(execution):
            assert advance_context_window(
                **key, window_id="before-stop", messages=[{"message_id": "user"}]
            ) is not None

        if stop_case == "terminated":
            stop_requested.set()
            await harness._st.supervisor_task

        if stop_case == "cancelled":
            waiter = asyncio.create_task(harness.stop())
            await asyncio.wait_for(teardown_started.wait(), timeout=2)
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            assert current_context_window_messages(**key)
            allow_teardown.set()

        if stop_case == "failed":
            with pytest.raises(RuntimeError, match="teardown failed"):
                await harness.stop()
        else:
            await harness.stop()
            parent_clear.assert_awaited_once()
            react_clear.assert_awaited_once()

        assert current_context_window_messages(**key) is None
        assert harness._interaction_trajectory_execution is None
    finally:
        stop_requested.set()
        allow_teardown.set()
        harness._finish_interaction_trajectory_execution(harness._interaction_trajectory_execution)
        finish_trajectory_execution(execution)


def test_teardown_tools_logs_tag_remove_failures(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Owner-tag sweep failures must not stay silent on the release path."""

    class _FakeResourceMgr:
        def remove_tool(self, *args, **kwargs):
            return Error("boom")

    import openjiuwen.core.runner as runner_mod

    monkeypatch.setattr(runner_mod.Runner, "resource_mgr", _FakeResourceMgr())

    am = AbilityManager(owner_id="agent-x")
    with caplog.at_level(logging.WARNING):
        am.teardown_tools()

    assert any(
        "remove_tool failed" in record.message and "ability-owner:agent-x" in record.message
        for record in caplog.records
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("replace_execution", [False, True])
async def test_failed_controller_stop_releases_only_the_old_window_after_switch(replace_execution: bool) -> None:
    agent = DeepAgent(AgentCard(name="force-cleanup", description="test"))
    session_id = "force-cleanup"
    key = {"session_id": session_id, "subject_id": "main"}
    config = ControllerConfig()
    scheduler = TaskScheduler(
        config=config,
        task_manager=TaskManager(config=config),
        context_engine=MagicMock(),
        ability_manager=agent.ability_manager,
        event_queue=MagicMock(),
        card=agent.card,
    )
    old_session = Session(session_id=session_id)
    controller = SimpleNamespace(
        unbind_session=AsyncMock(),
        stop=AsyncMock(side_effect=RuntimeError("controller stop failed")),
        task_scheduler=scheduler,
    )
    agent._bound_session_id = session_id
    agent._loop_session = old_session
    agent._loop_controller = controller
    execution = begin_trajectory_execution(**key)
    agent._retained_trajectory_execution = execution
    started = asyncio.Event()
    finishing = asyncio.Event()
    allow_exit = asyncio.Event()
    replacement = None

    async def old_task() -> None:
        with trajectory_producer(execution):
            assert advance_context_window(**key, window_id="old", messages=[{"message_id": "old"}])
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                finishing.set()
                await allow_exit.wait()

    await scheduler.start()
    task = asyncio.create_task(old_task())
    scheduler._running_tasks["old-task"] = (None, task)
    new_session = Session(session_id="switch-target")
    new_controller = None
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        _, new_controller = await asyncio.wait_for(agent._setup_task_loop(new_session), timeout=2)
        await asyncio.wait_for(finishing.wait(), timeout=2)
        cleanup, = agent._retired_controller_cleanups

        assert agent._loop_session is new_session
        assert agent._loop_controller is new_controller
        assert agent._retained_trajectory_execution is None
        assert not cleanup.done()
        assert is_trajectory_execution_active(execution)
        assert current_context_window_messages(**key) == [{"message_id": "old"}]
        controller.stop.assert_awaited_once()

        if replace_execution:
            replacement = begin_trajectory_execution(**key)
            agent._retained_trajectory_execution = replacement
            with trajectory_producer(replacement):
                assert advance_context_window(**key, window_id="new", messages=[{"message_id": "new"}])

        allow_exit.set()
        await asyncio.wait_for(cleanup, timeout=2)

        assert task.done()
        assert not agent._retired_controller_cleanups
        assert agent._loop_controller is new_controller
        assert agent._retained_trajectory_execution == replacement
        expected = [{"message_id": "new"}] if replace_execution else None
        assert current_context_window_messages(**key) == expected
    finally:
        allow_exit.set()
        await asyncio.gather(*agent._retired_controller_cleanups, return_exceptions=True)
        await scheduler.stop_and_wait_for_tasks()
        if new_controller is not None:
            await new_controller.unbind_session(new_session)
            await new_controller.stop()
        finish_trajectory_execution(execution)
        if replacement is not None:
            finish_trajectory_execution(replacement)


@pytest.mark.asyncio
async def test_interaction_stop_failure_releases_window_when_original_producer_exits() -> None:
    agent = DeepAgent(AgentCard(name="interaction-stop-failure", description="test"))
    session_id = "interaction-stop-failure"
    key = {"session_id": session_id, "subject_id": "main"}
    agent._interaction_started = True
    agent._interaction_session = Session(session_id=session_id)
    agent._interaction_output.shutdown = AsyncMock(side_effect=RuntimeError("output shutdown failed"))
    execution = begin_trajectory_execution(**key)
    agent._interaction_trajectory_execution = execution

    try:
        with trajectory_producer(execution):
            assert advance_context_window(**key, window_id="first", messages=[{"message_id": "user"}])
            with pytest.raises(RuntimeError, match="output shutdown failed"):
                await agent.stop()

            assert agent._interaction_trajectory_execution is None
            assert not is_trajectory_execution_active(execution)
            assert current_context_window_messages(**key)
            assert advance_context_window(**key, window_id="tail", messages=[{"message_id": "tail"}])

        assert current_context_window_messages(**key) is None
    finally:
        finish_trajectory_execution(execution)
