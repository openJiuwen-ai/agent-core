# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import pytest

from openjiuwen.core.runner.message_queue_base import StreamQueueMessage
from openjiuwen.core.runner.message_queue_inmemory import SubscriptionInMemory


class TestStreamQueueMessageResponseValidation:
    """Regression tests: _handle_response must raise ValueError for invalid
    StreamQueueMessage responses instead of calling the response value.

    Bug: the StreamQueueMessage branch used ``raise response(...)``, so an
    empty/None response raised TypeError (``None(...)``) and a non-iterator
    response raised TypeError (``str(...) is not callable``), masking the
    real validation error. The InvokeQueueMessage branch already used
    ValueError correctly.
    """

    @pytest.mark.asyncio
    async def test_stream_response_empty_raises_value_error(self):
        subscription = SubscriptionInMemory()
        message = StreamQueueMessage()
        message.payload = "stream payload"

        with pytest.raises(ValueError, match="response is empty"):
            await subscription._handle_response(message, None)

    @pytest.mark.asyncio
    async def test_stream_response_not_iterator_raises_value_error(self):
        subscription = SubscriptionInMemory()
        message = StreamQueueMessage()
        message.payload = "stream payload"

        with pytest.raises(ValueError, match="StreamQueueMessage need AsyncIterator response"):
            await subscription._handle_response(message, "not-iterator")
