#!/usr/bin/env python
# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""Regression tests for GitCode #2998: ResponseCollector TTL semantics."""

import asyncio
import time

import pytest

from openjiuwen.core.runner.drunner.dmessage_queue.dsubscription.response_collector import (
    DEFAULT_TTL,
    UNLIMITED_TTL,
    ResponseCollector,
)
from openjiuwen.core.runner.drunner.dmessage_queue.message import DMessageType, DmqResponseMessage, ResultType


def _chunk(seq: int, last: bool = False) -> DmqResponseMessage:
    return DmqResponseMessage(
        message_id="m",
        payload=f"chunk-{seq}",
        result_type=ResultType.MESSAGE,
        seq=seq,
        last_chunk=last,
    )


@pytest.mark.asyncio
async def test_unlimited_ttl_keeps_no_expiry_task():
    """timeout=0 (UNLIMITED_TTL) must not be coerced into a 30s TTL."""
    collector = ResponseCollector(message_id="s1", receiver_id="r", ttl=UNLIMITED_TTL)
    assert collector.ttl is None
    await collector.start()
    assert collector._expire_task is None

    async def feeder():
        await asyncio.sleep(0.1)
        await collector.put_message(_chunk(0))
        await collector.put_message(_chunk(1))
        await collector.put_message(_chunk(2, last=True))

    task = asyncio.create_task(feeder())
    try:
        received = [c async for c in collector.stream(timeout=1.0)]
        assert received == ["chunk-0", "chunk-1"]
    finally:
        await task
        await collector.close()


@pytest.mark.asyncio
async def test_active_stream_not_killed_by_total_duration():
    """Continuous chunks over the TTL window must keep the collector alive."""
    ttl = 0.3
    collector = ResponseCollector(message_id="s2", receiver_id="r", ttl=ttl, idle_ttl=True)
    await collector.start()
    count = 10

    async def feeder():
        for i in range(count):
            await asyncio.sleep(0.08)
            await collector.put_message(_chunk(i))
        await collector.put_message(_chunk(count, last=True))

    task = asyncio.create_task(feeder())
    try:
        received = [c async for c in collector.stream()]
        assert received == [f"chunk-{i}" for i in range(count)]
        assert not collector.is_expired()
    finally:
        await task
        await collector.close()


@pytest.mark.asyncio
async def test_idle_expiry_does_not_drop_buffered_messages_for_slow_consumer():
    """Producer-supplied buffered responses must survive idle TTL for slow consumers."""
    collector = ResponseCollector(message_id="s6", receiver_id="r", ttl=0.15, idle_ttl=True)
    await collector.start()
    await collector.put_message(_chunk(0))
    await collector.put_message(_chunk(1))
    await collector.put_message(_chunk(2, last=True))
    await asyncio.sleep(0.30)  # past the idle TTL while queue still has data
    assert not collector.is_expired()
    assert collector.queue.qsize() == 3
    # last_chunk=True is the MQ empty marker: terminates the stream without yielding
    received = [c async for c in collector.stream(timeout=1.0)]
    assert received == ["chunk-0", "chunk-1"]
    assert not collector.is_expired()
    await collector.close()


@pytest.mark.asyncio
async def test_slow_consumer_processing_does_not_expire_inflight_response():
    """Slow processing of one chunk must not kill a buffered next response."""
    collector = ResponseCollector(message_id="s7", receiver_id="r", ttl=0.15, idle_ttl=True)
    await collector.start()
    await collector.put_message(_chunk(0))
    await collector.put_message(_chunk(1, last=True))
    assert await collector._take_message() == _chunk(0)
    await asyncio.sleep(0.22)  # consumer processing exceeds idle TTL
    assert not collector.is_expired()
    assert collector.queue.qsize() == 1
    nxt = await collector._take_message()
    assert nxt.payload == "chunk-1"
    assert collector.is_active()
    await collector.close()


@pytest.mark.asyncio
async def test_idle_collector_still_expires():
    """An idle collector must still expire after ttl seconds."""
    collector = ResponseCollector(message_id="s3", receiver_id="r", ttl=0.2)
    await collector.start()
    with pytest.raises(TimeoutError):
        async for _ in collector.stream():
            pass
    assert collector.is_expired()
    await collector.close()


@pytest.mark.asyncio
async def test_omitted_ttl_keeps_default():
    """Callers that omit ttl keep the historical 30s default."""
    collector = ResponseCollector(message_id="s4", receiver_id="r")
    assert collector.ttl == DEFAULT_TTL
    await collector.close()


@pytest.mark.asyncio
async def test_mq_client_passes_unlimited_ttl_and_idle_ttl_to_collector():
    """Core #2998 fix: timeout=0 must register UNLIMITED_TTL and stream must use idle_ttl."""
    from unittest.mock import AsyncMock

    from openjiuwen.core.runner.drunner.remote_client.mq_remote_clent import MqRemoteClient
    from openjiuwen.core.runner.drunner.remote_client.remote_client_config import RemoteClientConfig

    client = MqRemoteClient(RemoteClientConfig(id="r", topic="t"))
    client.reply_topic = "reply"
    client.mq = type("MQ", (), {"produce_message": AsyncMock()})()

    stream_collector = ResponseCollector(message_id="m", receiver_id="r", ttl=None, idle_ttl=True)
    await stream_collector.start()
    await stream_collector.put_message(_chunk(0))
    await stream_collector.put_message(_chunk(1, last=True))
    invoke_collector = ResponseCollector(message_id="m2", receiver_id="r", ttl=None)
    await invoke_collector.start()
    await invoke_collector.put_message(_chunk(0, last=True))
    client.system_reply_sub = type("Sub", (), {
        "register_collector": AsyncMock(),
        "unregister_collector": AsyncMock(),
    })()

    # invoke(timeout=0) -> UNLIMITED_TTL, idle_ttl=False
    reg_invoke = AsyncMock(return_value=invoke_collector)
    client.system_reply_sub.register_collector = reg_invoke
    await client.invoke({"k": "v"}, timeout=0)
    assert reg_invoke.call_args.kwargs["ttl"] is UNLIMITED_TTL
    assert not reg_invoke.call_args.kwargs.get("idle_ttl", False)

    # stream(timeout=0) -> UNLIMITED_TTL, idle_ttl=True
    reg_stream = AsyncMock(return_value=stream_collector)
    client.system_reply_sub.register_collector = reg_stream
    received = [c async for c in client.stream({"k": "v"}, timeout=0)]
    assert received == ["chunk-0"]
    assert reg_stream.call_args.kwargs["ttl"] is UNLIMITED_TTL
    assert reg_stream.call_args.kwargs["idle_ttl"] is True
    await stream_collector.close()
    await invoke_collector.close()


@pytest.mark.asyncio
async def test_mq_stream_request_has_no_server_side_total_expiry():
    """Stream requests must not set expire_at, otherwise MqServerAdapter kills active streams."""
    from unittest.mock import AsyncMock

    from openjiuwen.core.runner.drunner.remote_client.mq_remote_clent import MqRemoteClient
    from openjiuwen.core.runner.drunner.remote_client.remote_client_config import RemoteClientConfig

    client = MqRemoteClient(RemoteClientConfig(id="r", topic="t"))
    client.reply_topic = "reply"
    sent = []
    client.mq = type("MQ", (), {"produce_message": AsyncMock(side_effect=lambda topic, msg: sent.append(msg))})()

    collector = ResponseCollector(message_id="m", receiver_id="r", ttl=0.3, idle_ttl=True)
    await collector.start()
    await collector.put_message(_chunk(0))
    await collector.put_message(_chunk(1, last=True))

    sub = type("Sub", (), {
        "register_collector": AsyncMock(return_value=collector),
        "unregister_collector": AsyncMock(),
    })()
    client.system_reply_sub = sub

    received = [c async for c in client.stream({"k": "v"}, timeout=0.3)]
    assert received == ["chunk-0"]
    assert len(sent) == 2
    assert sent[0].enable_stream is True
    assert sent[0].expire_at is None
    assert sent[0].stream_idle_timeout == 0.3
    # STOP sent once on stream close (no duplicate from finally).
    assert sent[1].type == DMessageType.STOP
    await collector.close()


@pytest.mark.asyncio
async def test_mq_stream_early_break_sends_stop():
    """Early consumer exit (GeneratorExit) must send STOP to avoid an orphan task."""
    from unittest.mock import AsyncMock

    from openjiuwen.core.runner.drunner.dmessage_queue.message import DMessageType
    from openjiuwen.core.runner.drunner.remote_client.mq_remote_clent import MqRemoteClient
    from openjiuwen.core.runner.drunner.remote_client.remote_client_config import RemoteClientConfig

    client = MqRemoteClient(RemoteClientConfig(id="r", topic="t"))
    client.reply_topic = "reply"
    sent = []
    client.mq = type("MQ", (), {"produce_message": AsyncMock(side_effect=lambda topic, msg: sent.append(msg))})()

    collector = ResponseCollector(message_id="m", receiver_id="r", ttl=0.3, idle_ttl=True)
    await collector.start()
    await collector.put_message(_chunk(0))
    await collector.put_message(_chunk(1, last=True))

    sub = type("Sub", (), {
        "register_collector": AsyncMock(return_value=collector),
        "unregister_collector": AsyncMock(),
    })()
    client.system_reply_sub = sub

    gen = client.stream({"k": "v"}, timeout=0.3)
    first = await gen.__anext__()
    assert first == "chunk-0"
    await gen.aclose()
    assert any(m.type == DMessageType.STOP for m in sent)
    await collector.close()


@pytest.mark.asyncio
async def test_mq_stream_timeout_sends_stop():
    """TimeoutError while consuming a stream must send STOP to avoid an orphan task."""
    from unittest.mock import AsyncMock

    from openjiuwen.core.runner.drunner.dmessage_queue.message import DMessageType
    from openjiuwen.core.runner.drunner.remote_client.mq_remote_clent import MqRemoteClient
    from openjiuwen.core.runner.drunner.remote_client.remote_client_config import RemoteClientConfig

    client = MqRemoteClient(RemoteClientConfig(id="r", topic="t"))
    client.reply_topic = "reply"
    sent = []
    client.mq = type("MQ", (), {"produce_message": AsyncMock(side_effect=lambda topic, msg: sent.append(msg))})()

    collector = ResponseCollector(message_id="m", receiver_id="r", ttl=0.1, idle_ttl=True)
    await collector.start()
    sub = type("Sub", (), {
        "register_collector": AsyncMock(return_value=collector),
        "unregister_collector": AsyncMock(),
    })()
    client.system_reply_sub = sub

    with pytest.raises(TimeoutError):
        async for _ in client.stream({"k": "v"}, timeout=0.1):
            pass
    stops = [m for m in sent if m.type == DMessageType.STOP]
    assert len(stops) == 1
    await collector.close()


@pytest.mark.asyncio
async def test_mq_invoke_timeout_sends_stop():
    """TimeoutError in invoke() must send STOP to avoid an orphan task."""
    from unittest.mock import AsyncMock

    from openjiuwen.core.runner.drunner.dmessage_queue.message import DMessageType
    from openjiuwen.core.runner.drunner.remote_client.mq_remote_clent import MqRemoteClient
    from openjiuwen.core.runner.drunner.remote_client.remote_client_config import RemoteClientConfig

    client = MqRemoteClient(RemoteClientConfig(id="r", topic="t"))
    client.reply_topic = "reply"
    sent = []
    client.mq = type("MQ", (), {"produce_message": AsyncMock(side_effect=lambda topic, msg: sent.append(msg))})()

    collector = ResponseCollector(message_id="m", receiver_id="r", ttl=0.1)
    await collector.start()
    sub = type("Sub", (), {
        "register_collector": AsyncMock(return_value=collector),
        "unregister_collector": AsyncMock(),
    })()
    client.system_reply_sub = sub

    with pytest.raises(TimeoutError):
        await client.invoke({"k": "v"}, timeout=0.1)
    stops = [m for m in sent if m.type == DMessageType.STOP]
    assert len(stops) == 1
    assert stops[0].expire_at > time.time()
    await collector.close()


@pytest.mark.asyncio
async def test_timeout_sends_stop_with_matching_message_id_for_invoke_and_stream():
    """Both invoke() and stream() must send STOP on TimeoutError with the request's message_id."""
    from unittest.mock import AsyncMock, patch

    from openjiuwen.core.runner.drunner.remote_client.mq_remote_clent import MqRemoteClient
    from openjiuwen.core.runner.drunner.remote_client.remote_client_config import RemoteClientConfig

    client = MqRemoteClient(RemoteClientConfig(id="r", topic="t"))
    client.reply_topic = "reply"
    client.mq = type("MQ", (), {"produce_message": AsyncMock()})()

    async def _run_timeout(kind):
        empty = ResponseCollector(message_id=f"{kind}-m", receiver_id="r", ttl=0.1,
                                  idle_ttl=(kind == "stream"))
        await empty.start()
        client.system_reply_sub = type("Sub", (), {
            "register_collector": AsyncMock(return_value=empty),
            "unregister_collector": AsyncMock(),
        })()
        client.mq.produce_message.reset_mock()
        with patch.object(client, "_send_stop_message", new_callable=AsyncMock) as stop:
            with pytest.raises(TimeoutError):
                if kind == "invoke":
                    await client.invoke({"k": "v"}, timeout=0.1)
                else:
                    async for _ in client.stream({"k": "v"}, timeout=0.1):
                        pass
            assert stop.await_count == 1
            sent = getattr(client.mq.produce_message, "call_args_list", [])
            request_id = sent[0].args[1].message_id
            assert stop.await_args.args[0] == request_id
        await empty.close()

    await _run_timeout("invoke")
    await _run_timeout("stream")


@pytest.mark.asyncio
async def test_invoke_collector_keeps_total_duration_ttl():
    """Idle_ttl=False (invoke) must keep the total-duration TTL contract."""
    collector = ResponseCollector(message_id="s5", receiver_id="r", ttl=0.3, idle_ttl=False)
    await collector.start()

    async def feeder():
        for i in range(10):
            await asyncio.sleep(0.08)
            await collector.put_message(_chunk(i))

    task = asyncio.create_task(feeder())
    try:
        with pytest.raises(TimeoutError):
            async for _ in collector.stream():
                pass
        assert collector.is_expired()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await collector.close()


def _make_stop_client():
    """Build an MqRemoteClient with a recording MQ and a stub reply subscription."""
    from unittest.mock import AsyncMock

    from openjiuwen.core.runner.drunner.remote_client.mq_remote_clent import MqRemoteClient
    from openjiuwen.core.runner.drunner.remote_client.remote_client_config import RemoteClientConfig

    client = MqRemoteClient(RemoteClientConfig(id="r", topic="t"))
    client.reply_topic = "reply"
    sent = []
    client.mq = type("MQ", (), {
        "produce_message": AsyncMock(side_effect=lambda topic, msg: sent.append(msg))
    })()
    client.system_reply_sub = type("Sub", (), {
        "register_collector": AsyncMock(),
        "unregister_collector": AsyncMock(),
    })()
    return client, sent


@pytest.mark.asyncio
async def test_stream_stop_sent_once_on_all_exit_paths():
    """finally must send exactly one STOP for GeneratorExit, CancelledError,
    TimeoutError, BaseError, and normal completion, and always unregister."""
    from unittest.mock import AsyncMock

    from openjiuwen.core.common.exception.codes import StatusCode
    from openjiuwen.core.common.exception.errors import BaseError, build_error
    from openjiuwen.core.runner.drunner.dmessage_queue.message import DMessageType

    async def _run_case(name, exit_mode):
        client, sent = _make_stop_client()
        collector = ResponseCollector(message_id="m", receiver_id="r",
                                      ttl=0.05 if exit_mode == "timeout" else None,
                                      idle_ttl=True)
        await collector.start()
        if exit_mode != "timeout":
            await collector.put_message(_chunk(0))
            await collector.put_message(_chunk(1, last=True))
        client.system_reply_sub.register_collector = AsyncMock(return_value=collector)

        gen = client.stream({"k": "v"}, timeout=0)
        if exit_mode == "generator_exit":
            assert await gen.__anext__() == "chunk-0"
            await gen.aclose()
        elif exit_mode == "timeout":
            with pytest.raises(TimeoutError):
                async for _ in client.stream({"k": "v"}, timeout=0.05):
                    pass
        elif exit_mode == "cancelled_error":
            async def cancelled_stream(timeout=None):
                yield _chunk(0)
                raise asyncio.CancelledError()

            client.system_reply_sub.register_collector = AsyncMock(return_value=type("C", (), {
                "stream": cancelled_stream,
            })())
            with pytest.raises(asyncio.CancelledError):
                async for _ in client.stream({"k": "v"}, timeout=0):
                    pass
        elif exit_mode == "base_error":
            async def failing_stream(timeout=None):
                yield _chunk(0)
                raise build_error(StatusCode.REMOTE_AGENT_RESPONSE_PROCESS_ERROR, message_id="m")

            client.system_reply_sub.register_collector = AsyncMock(return_value=type("C", (), {
                "stream": failing_stream,
            })())
            with pytest.raises(BaseError):
                async for _ in client.stream({"k": "v"}, timeout=0):
                    pass
        elif exit_mode == "normal":
            assert [c async for c in client.stream({"k": "v"}, timeout=0)] == ["chunk-0"]

        stops = [m for m in sent if m.type == DMessageType.STOP]
        assert len(stops) == 1, f"{name}: expected 1 STOP, got {len(stops)}"
        assert stops[0].expire_at > time.time(), f"{name}: STOP must not be expired"
        client.system_reply_sub.unregister_collector.assert_awaited_once()
        await collector.close()

    for name, mode in [
        ("generator_exit", "generator_exit"),
        ("cancelled_error", "cancelled_error"),
        ("timeout", "timeout"),
        ("base_error", "base_error"),
        ("normal", "normal"),
    ]:
        await _run_case(name, mode)


@pytest.mark.asyncio
async def test_stop_message_not_expired_when_request_timeout_is_zero():
    """request_timeout=0 (unbounded) must not make the STOP expire_at=now,
    otherwise MqServerAdapter._handle_message discards the STOP as expired."""
    from openjiuwen.core.runner.drunner.dmessage_queue.message import DMessageType
    from unittest.mock import AsyncMock

    client, sent = _make_stop_client()
    collector = ResponseCollector(message_id="m", receiver_id="r", ttl=None, idle_ttl=True)
    await collector.start()
    await collector.put_message(_chunk(0))
    await collector.put_message(_chunk(1, last=True))
    client.system_reply_sub.register_collector = AsyncMock(return_value=collector)

    # stream(timeout=0) -> STOP must not be expired
    gen = client.stream({"k": "v"}, timeout=0)
    await gen.__anext__()
    await gen.aclose()
    # invoke(timeout=0) -> STOP must not be expired
    await client.invoke({"k": "v"}, timeout=0)

    stops = [m for m in sent if m.type == DMessageType.STOP]
    assert len(stops) == 2
    now = time.time()
    for stop in stops:
        assert stop.expire_at is not None
        assert stop.expire_at > now
    await collector.close()


@pytest.mark.asyncio
async def test_invoke_unregisters_collector_when_stop_raises_base_exception():
    """STOP raising BaseException (e.g. CancelledError) must not skip collector unregistration.

    invoke() and stream() must both use nested try/finally so that the collector
    is always unregistered even when sending STOP fails with a BaseException.
    """
    from unittest.mock import AsyncMock

    for mode in ("invoke", "stream"):
        client, sent = _make_stop_client()
        # _send_stop_message only catches Exception; CancelledError escapes it.
        def _produce(topic, msg):
            if msg.type == DMessageType.STOP:
                raise asyncio.CancelledError("stop failed")
            sent.append(msg)

        client.mq.produce_message = AsyncMock(side_effect=_produce)
        collector = ResponseCollector(message_id="m", receiver_id="r", ttl=None, idle_ttl=(mode == "stream"))
        await collector.start()
        await collector.put_message(_chunk(0))
        await collector.put_message(_chunk(1, last=True))
        sub = client.system_reply_sub
        sub.register_collector = AsyncMock(return_value=collector)

        with pytest.raises(asyncio.CancelledError, match="stop failed"):
            if mode == "invoke":
                await client.invoke({"k": "v"}, timeout=0)
            else:
                async for _ in client.stream({"k": "v"}, timeout=0):
                    pass
        sub.unregister_collector.assert_awaited_once()
        await collector.close()


@pytest.mark.asyncio
async def test_take_message_refreshes_idle_clock_on_wait():
    """Entering the waiting state must refresh _last_activity and wake the TTL task.

    Otherwise the idle TTL task can stay parked forever in _activity_event.wait(),
    and consumer processing time is wrongly counted against the idle deadline.
    """
    collector = ResponseCollector(message_id="s8", receiver_id="r", ttl=0.12, idle_ttl=True)
    # Deliberately stale idle clock and cleared event before entering the wait state.
    collector._last_activity = 0.0
    collector._activity_event.clear()

    waiter = asyncio.create_task(collector._take_message())
    await asyncio.sleep(0)
    assert collector._consumer_waiting is True
    assert collector._last_activity > 0.0, "entering wait must refresh the idle clock"
    assert collector._activity_event.is_set(), "entering wait must wake the TTL task"

    await collector.put_message(_chunk(0))
    assert await waiter == _chunk(0)
    await collector.close()


@pytest.mark.asyncio
async def test_idle_ttl_expires_when_waiting_without_messages():
    """An idle_ttl collector waiting on an empty queue must still expire on time."""
    collector = ResponseCollector(message_id="s9", receiver_id="r", ttl=0.12, idle_ttl=True)
    await collector.start()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(collector.result(), timeout=1.0)
    assert collector.is_expired()
    await collector.close()
