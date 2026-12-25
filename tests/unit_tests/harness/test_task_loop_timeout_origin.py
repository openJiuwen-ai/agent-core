# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""A task failure is distinct from the timeout of its observer."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from openjiuwen.harness.task_loop.task_loop_event_handler import TaskLoopEventHandler


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [None, 1.0])
async def test_inner_timeout_does_not_cancel_round_as_observer_deadline(timeout):
    handler = object.__new__(TaskLoopEventHandler)
    handler._current_future = asyncio.get_running_loop().create_future()
    failure = TimeoutError("inner tool deadline")
    handler._current_future.set_exception(failure)
    handler._round_id = 1
    handler._round_task_ids = {1: "task"}
    handler._cancel_timed_out_round = AsyncMock()
    with pytest.raises(TimeoutError) as error:
        await handler.wait_completion(timeout)
    assert error.value is failure
    handler._cancel_timed_out_round.assert_not_awaited()
    assert not handler._round_task_ids


@pytest.mark.asyncio
async def test_observer_deadline_still_cancels_its_round():
    handler = object.__new__(TaskLoopEventHandler)
    handler._current_future = asyncio.get_running_loop().create_future()
    handler._round_id = 1
    handler._round_task_ids = {1: "task"}
    handler._cancel_timed_out_round = AsyncMock()
    result = await handler.wait_completion(0.01)
    assert result.get("error")
    handler._cancel_timed_out_round.assert_awaited_once_with(1)
