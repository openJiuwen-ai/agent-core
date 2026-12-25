# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tests for async browser capability delegation."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from openjiuwen.harness.task_loop.session_spawn_executor import SessionSpawnExecutor


@pytest.mark.asyncio
async def test_executor_forwards_browser_capabilities_to_subagent_creation() -> None:
    task_manager = MagicMock()
    task_manager.get_task = AsyncMock(
        return_value=[
            SimpleNamespace(
                metadata={
                    "subagent_type": "browser_agent",
                    "task_description": "save the page",
                    "sub_session_id": "browser-session",
                    "browser_capabilities": ["pdf"],
                }
            )
        ]
    )
    subagent = MagicMock()
    subagent.invoke = AsyncMock(return_value={"output": "done"})
    subagent.prepare_task_resources = AsyncMock()
    subagent.cleanup_task_resources = AsyncMock()
    deep_agent = MagicMock()
    deep_agent.create_subagent.return_value = subagent
    dependencies = SimpleNamespace(
        config=MagicMock(),
        ability_manager=MagicMock(),
        context_engine=MagicMock(),
        task_manager=task_manager,
        event_queue=MagicMock(),
    )
    executor = SessionSpawnExecutor(dependencies, deep_agent)

    chunks = [chunk async for chunk in executor.execute_ability("task-1", MagicMock())]

    assert len(chunks) == 1
    deep_agent.create_subagent.assert_called_once_with(
        "browser_agent",
        "browser-session",
        browser_capabilities=["pdf"],
    )
    subagent.prepare_task_resources.assert_awaited_once()
    subagent.cleanup_task_resources.assert_awaited_once()


@pytest.mark.asyncio
async def test_task_failed_non_empty_for_empty_str_exception() -> None:
    """Empty-str exceptions (e.g. bare MemoryError) must fall back to exception class name."""
    from openjiuwen.core.controller.config import ControllerConfig
    from openjiuwen.core.controller.modules.task_scheduler import TaskScheduler
    from openjiuwen.core.controller.schema import EventType, TextDataFrame
    from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
    from openjiuwen.harness.task_loop.task_loop_event_executor import TaskLoopEventExecutor

    task_manager = MagicMock()
    task_manager.get_task = AsyncMock(return_value=[])
    deep_agent = SimpleNamespace(
        react_agent=MagicMock(invoke=AsyncMock(side_effect=MemoryError())),
        loop_coordinator=None,
        event_handler=None,
    )
    executor = TaskLoopEventExecutor(
        SimpleNamespace(
            config=MagicMock(),
            ability_manager=MagicMock(),
            context_engine=MagicMock(),
            task_manager=task_manager,
            event_queue=MagicMock(),
        ),
        deep_agent,
    )
    session = MagicMock()
    session.get_session_id.return_value = "sess-mem"
    state = SimpleNamespace(task_plan=SimpleNamespace(mark_in_progress=MagicMock(), mark_cancelled=MagicMock()))
    with (
        patch.object(TaskLoopEventExecutor, "_get_state", return_value=state),
        patch.object(
            TaskLoopEventExecutor,
            "_get_plan_task",
            return_value=SimpleNamespace(content="write chapter", description=None),
        ),
        patch.object(AgentCallbackContext, "fire", AsyncMock()),
    ):
        chunks = [chunk async for chunk in executor.execute_ability("task-mem", session)]

    assert len(chunks) == 1
    assert chunks[0].payload.type == EventType.TASK_FAILED
    assert isinstance(chunks[0].payload.data[0], TextDataFrame)
    assert chunks[0].payload.data[0].text == "MemoryError"
    state.task_plan.mark_cancelled.assert_called_once_with("task-mem", "MemoryError")

    scheduler = TaskScheduler(
        config=ControllerConfig(),
        task_manager=MagicMock(),
        context_engine=MagicMock(),
        ability_manager=MagicMock(),
        event_queue=MagicMock(),
        card=MagicMock(),
    )
    with (
        patch.object(scheduler, "execute_task", AsyncMock(side_effect=MemoryError())),
        patch.object(scheduler, "_handle_task_execution_failure", AsyncMock()) as mock_failure,
        patch.object(scheduler, "_ensure_session_completion_signal", AsyncMock()),
    ):
        await scheduler._execute_task_wrapper("task-sched", session)  # pylint: disable=protected-access
    mock_failure.assert_awaited_once_with("task-sched", session, "MemoryError")


@pytest.mark.asyncio
async def test_executor_forwards_str_parent_session_id_only_for_browser() -> None:
    def _make_executor(meta: dict) -> tuple[SessionSpawnExecutor, MagicMock]:
        task_manager = MagicMock()
        task_manager.get_task = AsyncMock(return_value=[SimpleNamespace(metadata=meta)])
        subagent = MagicMock()
        subagent.invoke = AsyncMock(return_value={"output": "done"})
        subagent.prepare_task_resources = AsyncMock()
        subagent.cleanup_task_resources = AsyncMock()
        deep_agent = MagicMock()
        deep_agent.create_subagent.return_value = subagent
        deps = SimpleNamespace(
            config=MagicMock(),
            ability_manager=MagicMock(),
            context_engine=MagicMock(),
            task_manager=task_manager,
            event_queue=MagicMock(),
        )
        return SessionSpawnExecutor(deps, deep_agent), deep_agent

    # 1. browser_agent with parent_session_id from session.get_session_id()
    ex1, da1 = _make_executor(
        {
            "subagent_type": "browser_agent",
            "task_description": "open page",
            "sub_session_id": "sub-1",
            "browser_capabilities": ["vision"],
        }
    )
    sess = MagicMock()
    sess.get_session_id.return_value = "root-from-session"
    [chunk async for chunk in ex1.execute_ability("t1", sess)]
    da1.create_subagent.assert_called_once_with(
        "browser_agent",
        "sub-1",
        browser_capabilities=["vision"],
        parent_session_id="root-from-session",
    )

    # 2. browser_runtime with explicit parent_session_id in metadata
    ex2, da2 = _make_executor(
        {
            "subagent_type": "browser_runtime",
            "task_description": "open page",
            "sub_session_id": "sub-2",
            "parent_session_id": "root-from-meta",
        }
    )
    [chunk async for chunk in ex2.execute_ability("t2", sess)]
    da2.create_subagent.assert_called_once_with(
        "browser_runtime",
        "sub-2",
        parent_session_id="root-from-meta",
    )

    # 3. Non-browser subagent must NOT receive parent_session_id
    ex3, da3 = _make_executor(
        {
            "subagent_type": "general-purpose",
            "task_description": "summarize",
            "sub_session_id": "sub-3",
            "parent_session_id": "root-from-meta",
        }
    )
    [chunk async for chunk in ex3.execute_ability("t3", sess)]
    da3.create_subagent.assert_called_once_with("general-purpose", "sub-3")

