# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Regression tests for server-side idle timer on stream requests (GitCode #2998)."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from openjiuwen.core.runner.drunner.dmessage_queue.message import DmqRequestMessage, DMessageType
from openjiuwen.core.runner.drunner.server_adapter.mq_server_adapter import MqServerAdapter


def _make_adapter() -> MqServerAdapter:
    adapter = object.__new__(MqServerAdapter)
    adapter.adapter_id = "adapter-idle"
    adapter._running_tasks = {}
    adapter._stream_idle_timers = {}
    adapter._loop = asyncio.get_running_loop()
    adapter.mq = SimpleNamespace(produce_message=AsyncMock())
    return adapter


@pytest.mark.asyncio
async def test_stream_idle_timer_refreshes_on_chunks():
    """Active stream outliving idle_timeout must not be cancelled by server timer."""
    adapter = _make_adapter()
    produced = 0

    async def stream_handler(payload):
        nonlocal produced
        for _ in range(6):
            await asyncio.sleep(0.08)
            produced += 1
            yield produced

    adapter.stream_handler = stream_handler
    message = DmqRequestMessage(
        message_id="stream-active",
        reply_topic="reply",
        enable_stream=True,
        stream_idle_timeout=0.2,
    )
    await adapter._handle_message(message)
    assert "stream-active" in adapter._stream_idle_timers
    task = adapter._running_tasks["stream-active"].task
    try:
        await asyncio.wait_for(asyncio.shield(task), 2.0)
        assert produced == 6
        assert not task.cancelled()
        assert "stream-active" not in adapter._stream_idle_timers
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_stream_idle_timer_cancels_stalled_task():
    """A stream that produces no chunks within idle_timeout must be cancelled."""
    adapter = _make_adapter()

    async def stalled_handler(payload):
        await asyncio.Event().wait()
        yield "never"

    adapter.stream_handler = stalled_handler
    message = DmqRequestMessage(
        message_id="stream-stalled",
        reply_topic="reply",
        enable_stream=True,
        stream_idle_timeout=0.12,
    )
    await adapter._handle_message(message)
    task = adapter._running_tasks["stream-stalled"].task
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(asyncio.shield(task), 1.0)
    assert task.cancelled()
    assert "stream-stalled" not in adapter._stream_idle_timers


@pytest.mark.asyncio
async def test_stop_clears_stream_idle_timer():
    """STOP must cancel the registered idle timer without leaking handles."""
    adapter = _make_adapter()

    async def stalled_handler(payload):
        await asyncio.Event().wait()
        yield "never"

    adapter.stream_handler = stalled_handler
    message = DmqRequestMessage(
        message_id="stream-stop",
        reply_topic="reply",
        enable_stream=True,
        stream_idle_timeout=30.0,
    )
    await adapter._handle_message(message)
    assert "stream-stop" in adapter._stream_idle_timers
    await adapter._handle_message(DmqRequestMessage(type=DMessageType.STOP, message_id="stream-stop"))
    assert "stream-stop" not in adapter._stream_idle_timers
    assert "stream-stop" not in adapter._running_tasks
