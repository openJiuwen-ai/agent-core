# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Model.stream closes the client stream as soon as the reader stops reading."""

import asyncio
import json
from contextlib import aclosing
from unittest.mock import patch

import httpx
import pytest

from openjiuwen.core.foundation.llm import (
    AssistantMessageChunk,
    Model,
    ModelClientConfig,
    ModelRequestConfig,
    ProviderType,
    UserMessage,
)
from openjiuwen.core.foundation.llm.model_clients.openai_model_client import OpenAIModelClient


class _ClientStream:
    """Client stream that records whether it was closed.

    Every stream it hands out is kept, as a caller might, so only an explicit
    close can end one: garbage collection never does it in these tests.
    """

    def __init__(self, close_error: Exception | None = None):
        self.close_error = close_error
        self.streams = []
        self.closed = False

    def __call__(self, **kwargs):
        stream = self._chunks()
        self.streams.append(stream)
        return stream

    async def _chunks(self):
        try:
            yield AssistantMessageChunk(content="frame-1")
            yield AssistantMessageChunk(content="frame-2")
        finally:
            self.closed = True
            if self.close_error is not None:
                raise self.close_error


class _HangingClientStream:
    """Client stream object (not a generator) that sends one chunk, then waits forever.

    Being an object, it doesn't close itself when a cancellation passes
    through it: only an explicit ``aclose`` closes it.
    """

    def __init__(self):
        self.sent = False
        self.closed = False

    def __call__(self, **kwargs):
        return self

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self.sent:
            self.sent = True
            return AssistantMessageChunk(content="frame-1")
        await asyncio.Event().wait()

    async def aclose(self) -> None:
        self.closed = True


def _build_model() -> Model:
    return Model(
        model_client_config=ModelClientConfig(
            client_provider=ProviderType.OpenAI,
            api_key="sk-test",
            api_base="https://api.openai.com/v1",
            verify_ssl=False,
        ),
        model_config=ModelRequestConfig(model="mock-model"),
    )


def _build_model_with_stream(stream_fn) -> Model:
    model = _build_model()
    model._client.stream = stream_fn
    return model


@pytest.mark.asyncio
async def test_model_stream_closes_client_stream_when_reader_stops_early():
    client_stream = _ClientStream()
    model = _build_model_with_stream(client_stream)

    async with aclosing(model.stream(messages=[])) as chunks:
        async for _ in chunks:
            break

    assert client_stream.closed is True


@pytest.mark.asyncio
async def test_model_stream_closes_client_stream_when_reader_raises():
    client_stream = _ClientStream()
    model = _build_model_with_stream(client_stream)

    with pytest.raises(RuntimeError, match="reader failed"):
        async with aclosing(model.stream(messages=[])) as chunks:
            async for _ in chunks:
                raise RuntimeError("reader failed")

    assert client_stream.closed is True


@pytest.mark.asyncio
async def test_model_stream_closes_client_stream_when_cancelled():
    client_stream = _HangingClientStream()
    model = _build_model_with_stream(client_stream)
    first_chunk = asyncio.Event()

    async def read():
        async for _ in model.stream(messages=[]):
            first_chunk.set()

    reader = asyncio.create_task(read())
    await first_chunk.wait()
    reader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reader

    assert client_stream.closed is True


@pytest.mark.asyncio
async def test_model_stream_read_to_the_end_is_unchanged():
    client_stream = _ClientStream()
    model = _build_model_with_stream(client_stream)

    received = [chunk.content async for chunk in model.stream(messages=[])]

    assert received == ["frame-1", "frame-2"]
    assert client_stream.closed is True


@pytest.mark.asyncio
async def test_model_stream_logs_close_failure_instead_of_raising():
    client_stream = _ClientStream(close_error=ValueError("close failed"))
    model = _build_model_with_stream(client_stream)

    with patch("openjiuwen.core.foundation.llm.model.llm_logger") as logger:
        async with aclosing(model.stream(messages=[])) as chunks:
            async for _ in chunks:
                break

    assert client_stream.closed is True
    assert logger.warning.call_args.args[0] == "Failed to close LLM client stream: %s"
    assert isinstance(logger.warning.call_args.args[1], ValueError)


class _ChatBody(httpx.AsyncByteStream):
    """Chat Completions SSE body that records whether the client closed it."""

    def __init__(self):
        self.closed = False

    async def __aiter__(self):
        for text in ("frame-1", "frame-2"):
            chunk = {
                "id": "chatcmpl-1",
                "object": "chat.completion.chunk",
                "created": 0,
                "model": "mock-model",
                "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}],
            }
            yield f"data: {json.dumps(chunk)}\n\n".encode()
        yield b"data: [DONE]\n\n"

    async def aclose(self) -> None:
        self.closed = True


def _serve_chat_bodies(monkeypatch) -> list[_ChatBody]:
    """Answer every request of every new httpx client with a tracked Chat SSE body."""
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(_ChatBody())
        return httpx.Response(200, stream=bodies[-1], headers={"content-type": "text/event-stream"})

    original_init = httpx.AsyncClient.__init__

    def init_with_handler(client, *args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        kwargs["trust_env"] = False
        kwargs.pop("proxy", None)
        kwargs.pop("mounts", None)
        original_init(client, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", init_with_handler)
    return bodies


@pytest.mark.asyncio
async def test_chat_stream_stopped_early_closes_response_but_keeps_shared_client(monkeypatch):
    bodies = _serve_chat_bodies(monkeypatch)
    # A Chat client cached by another test would not use the handler.
    await OpenAIModelClient.aclose()
    model = _build_model()
    try:
        shared_client = model._client._create_async_openai_client()
        async with aclosing(model.stream(messages=[UserMessage(content="hi")])) as chunks:
            async for _ in chunks:
                break

        # Closed at once, not when the abandoned stream is garbage collected.
        assert bodies[0].closed is True
        assert model._client._create_async_openai_client() is shared_client
        assert shared_client.is_closed() is False
    finally:
        await OpenAIModelClient.aclose()


@pytest.mark.asyncio
async def test_affinity_gateway_stream_stopped_early_closes_its_http_response(monkeypatch):
    bodies = _serve_chat_bodies(monkeypatch)
    await OpenAIModelClient.aclose()
    model = Model(
        model_client_config=ModelClientConfig(
            client_provider=ProviderType.OpenAI,
            api_key="sk-test",
            api_base="https://gateway.example.test/v1",
            verify_ssl=False,
            extensions={"kv_cache": {"mode": "affinity"}},
        ),
        model_config=ModelRequestConfig(model="mock-model"),
    )
    try:
        async with aclosing(model.stream(messages=[UserMessage(content="hi")])) as chunks:
            async for _ in chunks:
                break

        # The gateway path opens its own HTTP client; it is closed at once too.
        assert bodies[0].closed is True
    finally:
        await OpenAIModelClient.aclose()
