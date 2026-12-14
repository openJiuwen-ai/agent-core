# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""closing_quietly closes a model stream without letting a failed close hide why the stream ended."""

import asyncio

import pytest

from openjiuwen.core.foundation.llm.utils.stream_closing import closing_quietly


async def _stream_whose_close_fails():
    try:
        yield "partial"
        await asyncio.Event().wait()
        yield "never read"
    finally:
        raise RuntimeError("close failed")


@pytest.mark.asyncio
async def test_failing_close_keeps_the_error_that_ended_the_block():
    with pytest.raises(ValueError, match="reader failed"):
        async with closing_quietly(_stream_whose_close_fails()) as stream:
            async for _ in stream:
                raise ValueError("reader failed")


@pytest.mark.asyncio
async def test_failing_close_keeps_a_cancellation():
    async def read() -> None:
        async with closing_quietly(_stream_whose_close_fails()) as stream:
            async for _ in stream:
                await asyncio.Event().wait()

    task = asyncio.create_task(read())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
