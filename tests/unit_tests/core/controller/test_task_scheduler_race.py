"""Regression tests for task scheduler cancellation races."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from openjiuwen.core.controller.base import ControllerConfig
from openjiuwen.core.controller.modules.task_manager import TaskManager
from openjiuwen.core.controller.modules.task_scheduler import (
    TaskExecutor,
    TaskExecutorDependencies,
    TaskScheduler,
)
from openjiuwen.core.controller.schema import Task, TaskStatus, EventType, ControllerOutputChunk, \
    ControllerOutputPayload, TextDataFrame


class _NeverStartedExecutor(TaskExecutor):
    async def execute_ability(self, task_id, session):
        raise AssertionError("cancelled tasks must not execute")
        yield

    async def can_pause(self, task_id, session):
        return True, ""

    async def pause(self, task_id, session):
        return True

    async def can_cancel(self, task_id, session):
        return True, ""

    async def cancel(self, task_id, session):
        return True


class _CancelAfterReadTaskManager(TaskManager):
    """Cancel a task after returning the scheduler's stale snapshot."""

    def __init__(self):
        super().__init__(config={})
        self._cancel_after_read = True

    async def get_task(self, task_filter=None, *, deep_copy: bool = True):
        tasks = await super().get_task(task_filter, deep_copy=deep_copy)
        if self._cancel_after_read and tasks:
            self._cancel_after_read = False
            await super().update_task_status(tasks[0].task_id, TaskStatus.CANCELED)
        return tasks


@pytest.mark.asyncio
async def test_execute_task_skips_task_cancelled_after_snapshot():
    task_manager = _CancelAfterReadTaskManager()
    task = Task(
        session_id="session-1",
        task_id="task-1",
        task_type="test",
        status=TaskStatus.SUBMITTED,
    )
    await task_manager.add_task(task)

    scheduler = TaskScheduler(
        config=ControllerConfig(),
        task_manager=task_manager,
        context_engine=MagicMock(),
        ability_manager=MagicMock(),
        event_queue=MagicMock(),
        card=MagicMock(),
    )
    executor = _NeverStartedExecutor(
        TaskExecutorDependencies(
            config=ControllerConfig(),
            ability_manager=MagicMock(),
            context_engine=MagicMock(),
            task_manager=task_manager,
            event_queue=MagicMock(),
        )
    )
    scheduler.task_executor_registry.add_task_executor("test", lambda _: executor)

    await scheduler.execute_task("task-1", MagicMock())

    stored_task = (await task_manager.get_task())[0]
    assert stored_task.status is TaskStatus.CANCELED


class _HangingExecutor(TaskExecutor):
    """Executor whose execution hangs until the task gets cancelled."""

    async def execute_ability(self, task_id, session):
        await asyncio.Event().wait()
        yield

    async def can_pause(self, task_id, session):
        return True, ""

    async def pause(self, task_id, session):
        return True

    async def can_cancel(self, task_id, session):
        return True, ""

    async def cancel(self, task_id, session):
        return True


def _completion_chunks(session):
    """All all_tasks_processed chunks written to the session stream."""
    return [
        call.args[0]
        for call in session.write_stream.call_args_list
        if call.args
        and getattr(getattr(call.args[0], "payload", None), "type", None) == "all_tasks_processed"
    ]


async def _start_running_task(task_manager, executor):
    """Run a real WORKING task on a scheduler and return (scheduler, session)."""
    task = Task(
        session_id="session-1",
        task_id="task-1",
        task_type="test",
        status=TaskStatus.SUBMITTED,
    )
    await task_manager.add_task(task)

    scheduler = TaskScheduler(
        config=ControllerConfig(),
        task_manager=task_manager,
        context_engine=MagicMock(),
        ability_manager=MagicMock(),
        event_queue=MagicMock(),
        card=MagicMock(),
    )
    scheduler.task_executor_registry.add_task_executor("test", lambda _: executor)

    session = MagicMock()
    session.get_session_id.return_value = "session-1"
    session.write_stream = AsyncMock()
    scheduler._sessions["session-1"] = session

    exec_task = asyncio.create_task(scheduler._execute_task_wrapper("task-1", session))
    scheduler._running_tasks["task-1"] = (executor, exec_task)
    await asyncio.sleep(0.05)
    return scheduler, session


@pytest.mark.asyncio
async def test_cancel_task_emits_completion_signal_by_default():
    """Plain user-driven cancellation still ends the turn with the completion signal."""
    task_manager = TaskManager(config={})
    executor = _HangingExecutor(
        TaskExecutorDependencies(
            config=ControllerConfig(),
            ability_manager=MagicMock(),
            context_engine=MagicMock(),
            task_manager=task_manager,
            event_queue=MagicMock(),
        )
    )
    scheduler, session = await _start_running_task(task_manager, executor)

    assert await scheduler.cancel_task("task-1") is True

    chunks = _completion_chunks(session)
    assert len(chunks) == 1
    assert chunks[0].last_chunk is True


@pytest.mark.asyncio
async def test_cancel_task_skip_completion_signal_suppresses_premature_signal():
    """cancel-then-resubmit callers must not emit last_chunk before the resubmit.

    While cancel_task awaits the cancelled executor, the store shows no active
    task (this one is already CANCELED), so the wrapper's completion check
    would emit all_tasks_processed with last_chunk=True. The modify flow
    resubmits afterwards, and clients that end the turn on last_chunk would
    drop everything the resubmitted task produces.
    """
    task_manager = TaskManager(config={})
    executor = _HangingExecutor(
        TaskExecutorDependencies(
            config=ControllerConfig(),
            ability_manager=MagicMock(),
            context_engine=MagicMock(),
            task_manager=task_manager,
            event_queue=MagicMock(),
        )
    )
    scheduler, session = await _start_running_task(task_manager, executor)

    assert await scheduler.cancel_task("task-1", skip_completion_signal=True) is True

    assert _completion_chunks(session) == []
    # The suppression window is transient: it must not leak into later turns.
    assert scheduler._completion_signal_suppressed == set()


class _GatedCompletingExecutor(TaskExecutor):
    """Emits one TASK_COMPLETION chunk after an asyncio.Event is set."""

    def __init__(self, dependencies, gate):
        super().__init__(dependencies)
        self._gate = gate

    async def execute_ability(self, task_id, session):
        await self._gate.wait()
        yield ControllerOutputChunk(
            index=0,
            type="controller_output",
            payload=ControllerOutputPayload(
                type=EventType.TASK_COMPLETION,
                data=[TextDataFrame(type="text", text="done")],
            ),
        )

    async def can_pause(self, task_id, session):
        return True, ""

    async def pause(self, task_id, session):
        return True

    async def can_cancel(self, task_id, session):
        return True, ""

    async def cancel(self, task_id, session):
        return True


def _failed_chunks(session):
    """All TASK_FAILED chunks written to the session stream."""
    return [
        call.args[0]
        for call in session.write_stream.call_args_list
        if call.args
        and getattr(getattr(call.args[0], "payload", None), "type", None) == EventType.TASK_FAILED
    ]


@pytest.mark.asyncio
async def test_publish_failure_after_completion_keeps_terminal_status(monkeypatch):
    """A failed event publish must not rewrite a COMPLETED task as FAILED."""
    task_manager = TaskManager(config={})
    gate = asyncio.Event()
    executor = _GatedCompletingExecutor(
        TaskExecutorDependencies(
            config=ControllerConfig(),
            ability_manager=MagicMock(),
            context_engine=MagicMock(),
            task_manager=task_manager,
            event_queue=MagicMock(),
        ),
        gate,
    )

    task = Task(
        session_id="session-1",
        task_id="task-1",
        task_type="test",
        status=TaskStatus.SUBMITTED,
    )
    await task_manager.add_task(task)

    scheduler = TaskScheduler(
        config=ControllerConfig(),
        task_manager=task_manager,
        context_engine=MagicMock(),
        ability_manager=MagicMock(),
        event_queue=MagicMock(),
        card=MagicMock(),
    )
    scheduler.task_executor_registry.add_task_executor("test", lambda _: executor)

    session = MagicMock()
    session.get_session_id.return_value = "session-1"
    session.write_stream = AsyncMock()
    scheduler._sessions["session-1"] = session

    async def _boom(*args, **kwargs):
        raise RuntimeError("publish failed")

    monkeypatch.setattr(scheduler, "_publish_task_event", _boom)

    exec_task = asyncio.create_task(scheduler._execute_task_wrapper("task-1", session))
    scheduler._running_tasks["task-1"] = (executor, exec_task)

    gate.set()
    await asyncio.wait_for(exec_task, timeout=5)

    stored_task = (await task_manager.get_task())[0]
    assert stored_task.status is TaskStatus.COMPLETED
    assert _failed_chunks(session) == []
