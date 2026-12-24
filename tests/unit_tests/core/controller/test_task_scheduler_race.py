# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Regression tests for task scheduler cancellation and terminal events."""

import asyncio
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, MagicMock

import pytest

from openjiuwen.core.controller.base import ControllerConfig
from openjiuwen.core.controller.modules.task_manager import TaskManager
from openjiuwen.core.controller.modules.task_scheduler import (
    TaskExecutor,
    TaskExecutorDependencies,
    TaskScheduler,
)
from openjiuwen.core.controller.schema import (
    ControllerOutputChunk,
    ControllerOutputPayload,
    EventType,
    Task,
    TaskStatus,
    TextDataFrame,
)
from openjiuwen.core.session.agent import Session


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
        if call.args and getattr(getattr(call.args[0], "payload", None), "type", None) == "all_tasks_processed"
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
        if call.args and getattr(getattr(call.args[0], "payload", None), "type", None) == EventType.TASK_FAILED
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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("event_type", "failure_kind"),
    [
        (EventType.TASK_COMPLETION, "handler"),
        (EventType.TASK_INTERACTION, "handler"),
        (EventType.TASK_INTERACTION, "construction"),
        (EventType.TASK_COMPLETION, "spawn"),
        (EventType.TASK_COMPLETION, "cleanup"),
    ],
)
async def test_terminal_handler_failure_resolves_real_harness_future(
    event_type: EventType,
    failure_kind: str,
) -> None:
    """A failed terminal callback must deliver an error without changing task outcome."""
    from openjiuwen.core.controller.modules.event_queue import EventQueue
    from openjiuwen.core.session.agent import create_agent_session
    from openjiuwen.harness.task_loop.task_loop_event_handler import TaskLoopEventHandler

    config = ControllerConfig()
    manager = TaskManager(config={})
    queue = EventQueue(config)
    handler = TaskLoopEventHandler(MagicMock())
    handler.prepare_round()
    spawn_result = asyncio.get_running_loop().create_future()

    async def complete_spawn(task_id: str, inputs: object, *, is_error: bool) -> None:
        if not is_error:
            raise RuntimeError("spawn completion failed")
        spawn_result.set_result({"error": "spawn completion failed"})

    async def fail_handler(inputs: object) -> None:
        raise RuntimeError("terminal handler failed")

    if failure_kind == "handler":
        if event_type == EventType.TASK_COMPLETION:
            handler.handle_task_completion = fail_handler
        else:
            handler.handle_task_interaction = fail_handler
    if failure_kind == "spawn":
        handler._complete_session_spawn = complete_spawn
    queue.set_event_handler(handler)
    queue.start()
    session = create_agent_session(session_id="handler-failure")
    session.write_stream = AsyncMock()
    await queue.subscribe("agent-1", session.get_session_id())
    scheduler = TaskScheduler(
        config=config,
        task_manager=manager,
        context_engine=MagicMock(),
        ability_manager=MagicMock(),
        event_queue=queue,
        card=MagicMock(id="agent-1"),
    )
    from openjiuwen.harness.tools import SESSION_SPAWN_TASK_TYPE

    task_type = SESSION_SPAWN_TASK_TYPE if failure_kind == "spawn" else "test"
    if failure_kind == "cleanup":
        scheduler._prune_session_finished = AsyncMock(side_effect=RuntimeError("cleanup failed"))
    task = Task(
        session_id=session.get_session_id(),
        task_id="terminal-task",
        task_type=task_type,
        status=TaskStatus.SUBMITTED,
        input_required_fields=None if failure_kind == "construction" else {"answer": "string"},
    )
    await manager.add_task(task)
    dependencies = TaskExecutorDependencies(
        config=config,
        ability_manager=MagicMock(),
        context_engine=MagicMock(),
        task_manager=manager,
        event_queue=queue,
    )

    class Executor(_GatedCompletingExecutor):
        async def execute_ability(self, task_id: str, session: object):
            yield ControllerOutputChunk(
                index=0,
                type="controller_output",
                payload=ControllerOutputPayload(
                    type=event_type,
                    data=[TextDataFrame(type="text", text="done")],
                ),
            )

    executor = Executor(dependencies, asyncio.Event())
    scheduler.task_executor_registry.add_task_executor(task_type, lambda _: executor)
    try:
        await asyncio.wait_for(scheduler._execute_task_wrapper(task.task_id, session), timeout=2)
        waiting = spawn_result if failure_kind == "spawn" else handler.wait_completion(timeout=None)
        result = await asyncio.wait_for(waiting, timeout=1)
        if failure_kind == "cleanup":
            assert result == {"output": "done"}
        else:
            expected_error = {
                "handler": "terminal handler failed",
                "construction": "input_required_fields",
                "spawn": "spawn completion failed",
            }[failure_kind]
            assert expected_error in result["error"]
        stored = (await manager.get_task())[0]
        expected = TaskStatus.COMPLETED if event_type == EventType.TASK_COMPLETION else TaskStatus.INPUT_REQUIRED
        assert stored.status == expected
        assert scheduler._delivered_task_events == set()
    finally:
        await queue.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("event_type", "final_status"),
    [
        (EventType.TASK_COMPLETION, TaskStatus.COMPLETED),
        (EventType.TASK_INTERACTION, TaskStatus.INPUT_REQUIRED),
        (EventType.TASK_FAILED, TaskStatus.FAILED),
    ],
)
async def test_executor_close_failure_preserves_task_outcome(event_type: EventType, final_status: TaskStatus) -> None:
    """A producer teardown failure must leave the original terminal output intact."""
    task_manager = TaskManager(config={})
    task = Task(
        session_id="session-1",
        task_id="task-1",
        task_type="test",
        status=TaskStatus.SUBMITTED,
        input_required_fields={"answer": {"type": "string"}} if event_type == EventType.TASK_INTERACTION else None,
    )
    await task_manager.add_task(task)
    event_queue = MagicMock()
    event_queue.publish_event = AsyncMock()
    scheduler = TaskScheduler(
        config=ControllerConfig(suppress_completion_signal=True),
        task_manager=task_manager,
        context_engine=MagicMock(),
        ability_manager=MagicMock(),
        event_queue=event_queue,
        card=MagicMock(),
    )
    session = MagicMock(spec=Session)
    session.get_session_id.return_value = task.session_id
    session.write_stream = AsyncMock()
    terminal_chunk = ControllerOutputChunk(
        index=0,
        type="controller_output",
        payload=ControllerOutputPayload(type=event_type, data=[TextDataFrame(type="text", text="terminal output")]),
    )
    statuses_at_close = []
    stream_writes_at_close = []

    async def execute_ability(task_id: str, session: Session) -> AsyncIterator[ControllerOutputChunk]:
        try:
            yield terminal_chunk
        finally:
            statuses_at_close.append((await task_manager.get_task())[0].status)
            stream_writes_at_close.append(session.write_stream.await_count)
            raise RuntimeError("producer teardown failed")

    executor = MagicMock(spec=TaskExecutor)
    executor.execute_ability = execute_ability
    scheduler.task_executor_registry.add_task_executor("test", lambda _: executor)

    await scheduler._execute_task_wrapper(task.task_id, session)

    assert statuses_at_close == [TaskStatus.WORKING]
    assert stream_writes_at_close == [0]
    session.write_stream.assert_awaited_once_with(terminal_chunk)
    event_queue.publish_event.assert_awaited_once()
    published_event = event_queue.publish_event.await_args.args[2]
    assert published_event.event_type == event_type
    assert published_event.task.status == final_status
    assert (await task_manager.get_task())[0].status == final_status


class _PausableHangingExecutor(TaskExecutor):
    """Executor that can pause and whose execution hangs until cancelled."""

    def __init__(self, dependencies, pause_gate):
        super().__init__(dependencies)
        self._pause_gate = pause_gate

    async def execute_ability(self, task_id, session):
        await asyncio.Event().wait()
        yield

    async def can_pause(self, task_id, session):
        return True, ""

    async def pause(self, task_id, session):
        await self._pause_gate.wait()
        return True

    async def can_cancel(self, task_id, session):
        return True, ""

    async def cancel(self, task_id, session):
        return True


def _timeout_config():
    """ControllerConfig with a short task_timeout (bypasses the >=600s floor)."""
    config = ControllerConfig()
    config.task_timeout = 0.2
    return config


@pytest.mark.asyncio
async def test_pause_task_rejected_after_timeout_failure():
    """Issue #2916: pause must not overwrite FAILED while failure handling is in flight.

    The task hit task_timeout: the status is already FAILED and the failure
    event is still being published (the wrapper has not finished, so the task
    is still in _running_tasks). pause_task must fail without changing the
    status or publishing any event.
    """
    task_manager = TaskManager(config={})
    event_queue = MagicMock()
    event_queue.publish_event = AsyncMock()
    scheduler = TaskScheduler(
        config=_timeout_config(),
        task_manager=task_manager,
        context_engine=MagicMock(),
        ability_manager=MagicMock(),
        event_queue=event_queue,
        card=MagicMock(),
    )
    executor = _PausableHangingExecutor(
        TaskExecutorDependencies(
            config=scheduler.config,
            ability_manager=MagicMock(),
            context_engine=MagicMock(),
            task_manager=task_manager,
            event_queue=event_queue,
        ),
        asyncio.Event(),
    )
    scheduler.task_executor_registry.add_task_executor("test", lambda _: executor)

    session = MagicMock()
    session.get_session_id.return_value = "session-1"
    session.write_stream = AsyncMock()
    scheduler._sessions["session-1"] = session

    publish_started = asyncio.Event()
    release_publish = asyncio.Event()

    async def slow_publish(task_id, session_, chunk):
        # Hold the failure event "in the event queue" like the issue describes.
        publish_started.set()
        await release_publish.wait()

    scheduler._publish_task_event = slow_publish
    scheduler._prune_session_finished = AsyncMock()

    task = Task(
        session_id="session-1",
        task_id="task-1",
        task_type="test",
        status=TaskStatus.SUBMITTED,
    )
    await task_manager.add_task(task)
    exec_task = asyncio.create_task(scheduler._execute_task_wrapper("task-1", session))
    scheduler._running_tasks["task-1"] = (executor, exec_task)

    await asyncio.wait_for(publish_started.wait(), timeout=5)
    await asyncio.sleep(0.05)
    stored = (await task_manager.get_task())[0]
    assert stored.status is TaskStatus.FAILED
    assert "task-1" in scheduler._running_tasks

    assert await scheduler.pause_task("task-1") is False

    stored = (await task_manager.get_task())[0]
    assert stored.status is TaskStatus.FAILED
    assert stored.error_message == "Task timeout after 0.2 seconds"
    # No event may be published by the rejected pause.
    event_queue.publish_event.assert_not_awaited()

    release_publish.set()
    await asyncio.wait_for(exec_task, timeout=2)


@pytest.mark.asyncio
async def test_pause_task_rejected_when_task_fails_during_pause():
    """Issue #2916: a task that fails while executor.pause() runs must stay FAILED.

    The fast-fail snapshot check cannot catch this ordering (the status is
    still WORKING when pause_task starts), so the atomic try_pause_task
    write must reject the terminal overwrite.
    """
    task_manager = TaskManager(config={})
    pause_gate = asyncio.Event()
    executor = _PausableHangingExecutor(
        TaskExecutorDependencies(
            config=ControllerConfig(),
            ability_manager=MagicMock(),
            context_engine=MagicMock(),
            task_manager=task_manager,
            event_queue=MagicMock(),
        ),
        pause_gate,
    )
    scheduler, session = await _start_running_task(task_manager, executor)

    pause_call = asyncio.create_task(scheduler.pause_task("task-1"))
    await asyncio.sleep(0.05)  # Let pause_task block inside executor.pause().
    # The timeout failure handling lands FAILED while the pause is in flight.
    await task_manager.update_task_status("task-1", TaskStatus.FAILED, error_message="Task timeout after 0.2 seconds")
    pause_gate.set()

    assert await asyncio.wait_for(pause_call, timeout=2) is False
    stored = (await task_manager.get_task())[0]
    assert stored.status is TaskStatus.FAILED
    assert stored.error_message == "Task timeout after 0.2 seconds"


@pytest.mark.asyncio
async def test_pause_running_task_still_succeeds():
    """The existing success path must not regress: a WORKING task can be paused."""
    task_manager = TaskManager(config={})
    event_queue = MagicMock()
    event_queue.publish_event = AsyncMock()
    pause_gate = asyncio.Event()
    pause_gate.set()  # executor.pause completes immediately.
    executor = _PausableHangingExecutor(
        TaskExecutorDependencies(
            config=ControllerConfig(),
            ability_manager=MagicMock(),
            context_engine=MagicMock(),
            task_manager=task_manager,
            event_queue=event_queue,
        ),
        pause_gate,
    )
    scheduler = TaskScheduler(
        config=ControllerConfig(),
        task_manager=task_manager,
        context_engine=MagicMock(),
        ability_manager=MagicMock(),
        event_queue=event_queue,
        card=MagicMock(),
    )
    scheduler.task_executor_registry.add_task_executor("test", lambda _: executor)

    session = MagicMock()
    session.get_session_id.return_value = "session-1"
    session.write_stream = AsyncMock()
    scheduler._sessions["session-1"] = session

    task = Task(
        session_id="session-1",
        task_id="task-1",
        task_type="test",
        status=TaskStatus.SUBMITTED,
    )
    await task_manager.add_task(task)
    exec_task = asyncio.create_task(scheduler._execute_task_wrapper("task-1", session))
    scheduler._running_tasks["task-1"] = (executor, exec_task)
    await asyncio.sleep(0.05)

    assert await scheduler.pause_task("task-1") is True

    stored = (await task_manager.get_task())[0]
    assert stored.status is TaskStatus.PAUSED
    # Pausing must not publish any event of its own.
    event_queue.publish_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_pause_release_does_not_cancel_pending_failure_publication():
    """Review #4785 (yangzequ): a rejected pause must not cancel the wrapper.

    Ordering exercised here: pause_task blocks inside executor.pause(); the
    task then hits task_timeout, the status lands FAILED and the failure
    event publication is held in the queue. Releasing the pause gate lets
    pause_task reach the atomic write, which must reject it WITHOUT cancelling
    the wrapper — cancelling would abort the in-flight TASK_FAILED publication
    and the caller would never learn the task failed. The old ordering ran
    exec_task.cancel() before the atomic check and had exactly that defect.
    """
    task_manager = TaskManager(config={})
    event_queue = MagicMock()
    event_queue.publish_event = AsyncMock()
    scheduler = TaskScheduler(
        config=_timeout_config(),
        task_manager=task_manager,
        context_engine=MagicMock(),
        ability_manager=MagicMock(),
        event_queue=event_queue,
        card=MagicMock(),
    )
    pause_gate = asyncio.Event()
    executor = _PausableHangingExecutor(
        TaskExecutorDependencies(
            config=scheduler.config,
            ability_manager=MagicMock(),
            context_engine=MagicMock(),
            task_manager=task_manager,
            event_queue=event_queue,
        ),
        pause_gate,
    )
    scheduler.task_executor_registry.add_task_executor("test", lambda _: executor)

    session = MagicMock()
    session.get_session_id.return_value = "session-1"
    session.write_stream = AsyncMock()
    scheduler._sessions["session-1"] = session

    publish_started = asyncio.Event()
    release_publish = asyncio.Event()
    published_chunks = []

    async def slow_publish(task_id, session_, chunk):
        # Hold the failure event "in the event queue" like the review scenario.
        publish_started.set()
        published_chunks.append(chunk)
        await release_publish.wait()

    scheduler._publish_task_event = slow_publish
    scheduler._prune_session_finished = AsyncMock()

    task = Task(
        session_id="session-1",
        task_id="task-1",
        task_type="test",
        status=TaskStatus.SUBMITTED,
    )
    await task_manager.add_task(task)
    exec_task = asyncio.create_task(scheduler._execute_task_wrapper("task-1", session))
    scheduler._running_tasks["task-1"] = (executor, exec_task)

    pause_call = asyncio.create_task(scheduler.pause_task("task-1"))
    await asyncio.sleep(0.05)  # Let pause_task block inside executor.pause().
    # t=0.2: the timeout fires, FAILED is written and the publication hangs.
    await asyncio.wait_for(publish_started.wait(), timeout=5)
    stored = (await task_manager.get_task())[0]
    assert stored.status is TaskStatus.FAILED

    # Release the pause: pause_task resumes, the atomic write rejects it, and
    # the wrapper task must stay untouched.
    pause_gate.set()
    assert await asyncio.wait_for(pause_call, timeout=2) is False
    stored = (await task_manager.get_task())[0]
    assert stored.status is TaskStatus.FAILED
    assert stored.error_message == "Task timeout after 0.2 seconds"
    assert not exec_task.cancelled()

    # The pending failure publication lands once released.
    release_publish.set()
    await asyncio.wait_for(exec_task, timeout=2)
    assert not exec_task.cancelled()
    assert published_chunks and "timeout" in str(published_chunks[0])
