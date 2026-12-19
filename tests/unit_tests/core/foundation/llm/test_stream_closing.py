# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""closing_quietly closes a model stream without letting a failed close hide why the stream ended."""

import asyncio
from contextlib import aclosing
from unittest.mock import patch

import pytest

from openjiuwen.core.foundation.llm import AssistantMessageChunk, ModelClientConfig, ModelRequestConfig
from openjiuwen.core.foundation.llm.model_clients.responses_model_client import ResponsesModelClient
from openjiuwen.core.foundation.llm.utils.stream_closing import closing_quietly


async def _stream_whose_close_fails():
    try:
        yield "partial"
        await asyncio.Event().wait()
        yield "never read"
    finally:
        raise RuntimeError("close failed")


class _TransportWhoseStreamCloseFails:
    """Responses transport whose reply stream sends one chunk and then fails to close."""

    def stream_response(self, **kwargs):
        return self._chunks()

    async def _chunks(self):
        try:
            yield AssistantMessageChunk(content="partial")
            yield AssistantMessageChunk(content="never read")
        finally:
            raise RuntimeError("close failed")

    async def aclose(self) -> None:
        pass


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


@pytest.mark.asyncio
async def test_responses_stream_keeps_the_reader_error_when_its_reply_fails_to_close(monkeypatch):
    client = ResponsesModelClient(
        ModelRequestConfig(model="gpt-5.4-mini"),
        ModelClientConfig(client_provider="OpenAI", api_key="sk-test", api_base="https://api.openai.com/v1"),
    )
    monkeypatch.setattr(
        ResponsesModelClient, "_make_responses_transport", lambda self, *, timeout: _TransportWhoseStreamCloseFails()
    )

    with patch("openjiuwen.core.foundation.llm.utils.stream_closing.llm_logger") as logger:
        with pytest.raises(ValueError, match="reader failed"):
            async with aclosing(client.stream("hi")) as chunks:
                async for _ in chunks:
                    raise ValueError("reader failed")

    assert logger.warning.call_args.args[0] == "Failed to close the model stream: %s"
    assert str(logger.warning.call_args.args[1]) == "close failed"
