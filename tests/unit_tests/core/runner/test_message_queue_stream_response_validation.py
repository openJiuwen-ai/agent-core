#!/usr/bin/env python
# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""Regression tests for StreamQueueMessage response validation (#2610).

``SubscriptionInMemory._handle_response`` used to raise the handler's return
value itself (``raise response("...")``) when a StreamQueueMessage handler
returned ``None`` or a non-``AsyncIterator`` value. That produced a secondary
``TypeError: 'NoneType' object is not callable`` which hid the real validation
error. The validation must raise ``ValueError`` like the InvokeQueueMessage
branch does.
"""

import asyncio
from typing import Any, AsyncIterator

import pytest

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.runner.message_queue_base import StreamQueueMessage
from openjiuwen.core.runner.message_queue_inmemory import MessageQueueInMemory, SubscriptionInMemory


async def _none_handler(request: Any):
    return None


async def _str_handler(request: Any):
    return "not an async iterator"


async def _stream_handler(request: Any) -> AsyncIterator[str]:
    for i in range(3):
        yield f"{request}-{i}"


async def _consume(handler):
    mq = MessageQueueInMemory()
    mq.start()
    subscription = mq.subscribe("topic_stream_validation")
    subscription.set_message_handler(handler)
    subscription.activate()
    message = StreamQueueMessage()
    message.payload = "hello"
    message.response = asyncio.Future()
    try:
        await mq.produce_message("topic_stream_validation", message)
        try:
            result = await asyncio.wait_for(message.response, 2.0)
        except Exception as e:  # pylint: disable=broad-except
            result = e
        return message, result
    finally:
        await mq.unsubscribe("topic_stream_validation")
        await mq.stop()


@pytest.mark.asyncio
async def test_stream_handler_returning_none_reports_empty_response():
    message, result = await _consume(_none_handler)
    assert isinstance(result, ValueError)
    assert not isinstance(result, TypeError)
    assert "response is empty" in str(result)
    assert message.error_code == StatusCode.MESSAGE_QUEUE_MESSAGE_CONSUME_ERROR.code
    assert "response is empty" in str(message.error_msg)
    assert "not callable" not in str(message.error_msg)


@pytest.mark.asyncio
async def test_stream_handler_returning_non_async_iterator_reports_type_error_message():
    message, result = await _consume(_str_handler)
    assert isinstance(result, ValueError)
    assert "StreamQueueMessage need AsyncIterator response" in str(result)
    assert message.error_code == StatusCode.MESSAGE_QUEUE_MESSAGE_CONSUME_ERROR.code
    assert "StreamQueueMessage need AsyncIterator response" in str(message.error_msg)
    assert "not callable" not in str(message.error_msg)


@pytest.mark.asyncio
async def test_stream_handler_returning_async_iterator_still_succeeds():
    message, result = await _consume(_stream_handler)
    assert isinstance(result, AsyncIterator)
    assert [item async for item in result] == ["hello-0", "hello-1", "hello-2"]
    assert message.error_code == StatusCode.SUCCESS.code


@pytest.mark.asyncio
async def test_handle_response_raises_value_error_directly():
    subscription = SubscriptionInMemory.__new__(SubscriptionInMemory)
    message = StreamQueueMessage()
    message.response = asyncio.get_running_loop().create_future()
    with pytest.raises(ValueError, match="response is empty"):
        await subscription._handle_response(message, None)
    with pytest.raises(ValueError, match="need AsyncIterator response"):
        await subscription._handle_response(message, "plain")
