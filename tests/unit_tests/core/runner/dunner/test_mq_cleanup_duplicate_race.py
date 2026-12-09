# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""The MQ adapter done-callback must not delete a newer registration for the same msg_id.

When a duplicate message replaces an old task, the old task's done-callback may
fire after the new task has been registered. The callback used to pop the
registry unconditionally, deleting the NEW task's registration and making the
new task immune to STOP messages and timeout cancellation.

The same race exists in _cancel_task: it pops the registry after
``await task``, and a duplicate message may register a newer task while that
await is still pending.
"""

import asyncio

import pytest

from openjiuwen.core.runner.drunner.server_adapter.mq_server_adapter import MessageTask, MqServerAdapter


def _make_adapter() -> MqServerAdapter:
    adapter = object.__new__(MqServerAdapter)
    adapter.adapter_id = "adapter-1"
    adapter._running_tasks = {}  # type: ignore[attr-defined]
    return adapter


@pytest.mark.asyncio
async def test_cleanup_task_keeps_newer_registration_for_same_msg_id() -> None:
    async def _never() -> None:
        await asyncio.Event().wait()

    old_task = asyncio.create_task(_never())
    old_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await old_task

    new_task = asyncio.create_task(_never())
    try:
        adapter = _make_adapter()
        adapter._running_tasks["msg-1"] = MessageTask(message=object(), task=new_task)  # type: ignore[arg-type]

        # The old task's done-callback fires after the new task was registered.
        adapter._cleanup_task("msg-1", old_task)

        registered = adapter._running_tasks.get("msg-1")
        assert registered is not None, "new task registration was deleted by the old task's done-callback"
        assert registered.task is new_task
    finally:
        new_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await new_task


@pytest.mark.asyncio
async def test_cleanup_task_still_removes_registration_of_registered_task() -> None:
    async def _finish() -> None:
        pass

    task = asyncio.create_task(_finish())
    await task

    adapter = _make_adapter()
    adapter._running_tasks["msg-1"] = MessageTask(message=object(), task=task)  # type: ignore[arg-type]

    adapter._cleanup_task("msg-1", task)

    assert "msg-1" not in adapter._running_tasks


@pytest.mark.asyncio
async def test_cancel_task_keeps_newer_registration_for_same_msg_id() -> None:
    """旧任务的 _cancel_task 在 await 期间若同 msg_id 登记了新任务，收尾不得删除新登记。

    _cancel_task pops the registry after ``await task``; a duplicate message
    may have registered a NEW task for the same msg_id while that await was
    still pending. An unconditional pop would delete the new registration and
    make the new task immune to STOP messages and timeout cancellation.
    """
    adapter = _make_adapter()
    release_old = asyncio.Event()

    async def _stubborn_old() -> str:
        # 模拟收到取消请求后仍在收尾的任务：吞掉第一次取消请求，
        # 等放行事件后自行结束，从而拉开 _cancel_task 的 await task 窗口。
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await release_old.wait()
            return "old-done"

    old_task = asyncio.create_task(_stubborn_old())
    adapter._running_tasks["msg-1"] = MessageTask(message=object(), task=old_task)  # type: ignore[arg-type]

    canceller = asyncio.create_task(adapter._cancel_task("msg-1", inner_cancel=False))
    await asyncio.sleep(0.05)  # 等 _cancel_task 进入 task.cancel() + await task 挂起

    # await 期间 duplicate 消息把登记替换为新任务
    new_task = asyncio.create_task(asyncio.Event().wait())
    adapter._running_tasks["msg-1"] = MessageTask(message=object(), task=new_task)  # type: ignore[arg-type]

    release_old.set()
    await canceller

    registered = adapter._running_tasks.get("msg-1")
    assert registered is not None, "old _cancel_task deleted the newer task's registration"
    assert registered.task is new_task

    new_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await new_task


@pytest.mark.asyncio
async def test_cancel_task_still_removes_registration_of_registered_task() -> None:
    adapter = _make_adapter()
    release = asyncio.Event()

    async def _stubborn() -> str:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await release.wait()
            return "done"

    task = asyncio.create_task(_stubborn())
    adapter._running_tasks["msg-1"] = MessageTask(message=object(), task=task)  # type: ignore[arg-type]

    canceller = asyncio.create_task(adapter._cancel_task("msg-1", inner_cancel=False))
    await asyncio.sleep(0.05)
    release.set()
    await canceller

    assert "msg-1" not in adapter._running_tasks


@pytest.mark.asyncio
async def test_cancel_task_returns_when_no_task_registered() -> None:
    adapter = _make_adapter()

    await adapter._cancel_task("missing", inner_cancel=False)

    assert adapter._running_tasks == {}
