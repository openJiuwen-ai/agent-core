# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import asyncio
import re

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.llm import (
    AssistantMessageChunk,
    Model,
    ModelClientConfig,
    ModelRequestConfig,
    ProviderType,
)


def _build_model_with_stream(
        stream_fn,
        *,
        first_timeout: float = 10.0,
        idle_timeout: float = 10.0,
) -> Model:
    model = Model(
        model_client_config=ModelClientConfig(
            client_provider=ProviderType.OpenAI,
            api_key="sk-test",
            api_base="https://api.openai.com/v1",
            verify_ssl=False,
            stream_first_chunk_timeout=first_timeout,
            stream_idle_timeout=idle_timeout,
        ),
        model_config=ModelRequestConfig(model="mock-model"),
    )
    model._client.stream = stream_fn
    return model


@pytest.mark.asyncio
async def test_model_stream_raises_first_chunk_timeout():
    async def slow_first_chunk_stream(**kwargs):
        await asyncio.sleep(0.05)
        yield AssistantMessageChunk(content="late-first")

    model = _build_model_with_stream(
        slow_first_chunk_stream,
        first_timeout=0.01,
        idle_timeout=1.0,
    )

    with pytest.raises(BaseError) as exc_info:
        async for _ in model.stream(messages=[]):
            pass

    message = str(exc_info.value)
    assert isinstance(exc_info.value.__cause__, TimeoutError)
    assert "LLM stream timeout" in message
    assert "stage=first_token" in message
    assert "chunk_count=0" in message
    assert "first_token_elapsed=" in message
    assert "total_elapsed=" in message
    assert "model=mock-model" in message


@pytest.mark.asyncio
async def test_model_stream_raises_idle_timeout_on_third_frame():
    async def slow_third_frame_stream(**kwargs):
        yield AssistantMessageChunk(content="frame-1")
        await asyncio.sleep(0.02)
        yield AssistantMessageChunk(content="frame-2")
        await asyncio.sleep(0.12)
        yield AssistantMessageChunk(content="frame-3")

    model = _build_model_with_stream(
        slow_third_frame_stream,
        first_timeout=1.0,
        idle_timeout=0.1,
    )
    received = []

    with pytest.raises(BaseError) as exc_info:
        async for chunk in model.stream(messages=[]):
            received.append(chunk.content)

    message = str(exc_info.value)
    assert received == ["frame-1", "frame-2"]
    assert isinstance(exc_info.value.__cause__, TimeoutError)
    assert "LLM stream timeout" in message
    assert "stage=idle_token" in message
    assert "chunk_count=2" in message
    assert "idle_elapsed=" in message
    assert "total_elapsed=" in message
    assert ", elapsed=" not in message
    idle_match = re.search(r"idle_elapsed=([0-9.]+)s", message)
    total_match = re.search(r"total_elapsed=([0-9.]+)s", message)
    assert idle_match is not None
    assert total_match is not None
    assert float(total_match.group(1)) >= float(idle_match.group(1))
    assert "model=mock-model" in message


@pytest.mark.asyncio
async def test_model_stream_timeout_carries_error_message_into_callback():
    """The LLM_CALL_ERROR event carries the built detail as error_message.

    The raised asyncio.TimeoutError renders as an empty string, so the span
    would otherwise record a blank cause even though the stage/timeout/chunk
    diagnostics were already assembled here.
    """
    from openjiuwen.core.runner import Runner
    from openjiuwen.core.runner.callback.events import LLMCallEvents

    captured: list[dict] = []

    async def capture_error(**kwargs):
        captured.append(kwargs)

    Runner.callback_framework.on(LLMCallEvents.LLM_CALL_ERROR)(capture_error)

    async def stalled_stream(**kwargs):
        await asyncio.sleep(1.0)
        yield AssistantMessageChunk(content="never")

    model = _build_model_with_stream(
        stalled_stream,
        first_timeout=0.01,
        idle_timeout=0.01,
    )

    with pytest.raises(BaseError):
        async for _ in model.stream(messages=[]):
            pass

    assert captured, "LLM_CALL_ERROR must be triggered on stream timeout"
    event_kwargs = captured[-1]
    assert isinstance(event_kwargs.get("error"), asyncio.TimeoutError)
    error_message = event_kwargs.get("error_message")
    assert isinstance(error_message, str)
    assert "LLM stream timeout" in error_message
    assert "stage=first_token" in error_message
    assert "chunk_count=0" in error_message
    assert "model=mock-model" in error_message


@pytest.mark.asyncio
async def test_model_stream_role_only_delta_does_not_satisfy_first_token_timeout():
    async def role_delta_then_stall_stream(**kwargs):
        yield AssistantMessageChunk(content="")
        await asyncio.sleep(0.2)
        yield AssistantMessageChunk(content="late-token")

    model = _build_model_with_stream(
        role_delta_then_stall_stream,
        first_timeout=0.05,
        idle_timeout=1.0,
    )

    with pytest.raises(BaseError) as exc_info:
        async for _ in model.stream(messages=[]):
            pass

    message = str(exc_info.value)
    assert "stage=first_token" in message
    assert "chunk_count=1" in message
    assert "token_chunk_count=0" in message


@pytest.mark.asyncio
async def test_model_stream_heartbeat_deltas_do_not_reset_idle_timeout():
    async def heartbeat_stream(**kwargs):
        yield AssistantMessageChunk(content="token")
        for _ in range(10):
            await asyncio.sleep(0.03)
            yield AssistantMessageChunk(content="")
        yield AssistantMessageChunk(content="never")

    model = _build_model_with_stream(
        heartbeat_stream,
        first_timeout=1.0,
        idle_timeout=0.1,
    )
    received = []

    with pytest.raises(BaseError) as exc_info:
        async for chunk in model.stream(messages=[]):
            received.append(chunk.content)

    message = str(exc_info.value)
    assert "never" not in received
    assert "stage=idle_token" in message
    assert "token_chunk_count=1" in message


@pytest.mark.asyncio
async def test_model_stream_token_chunks_reset_idle_budget():
    async def steady_stream(**kwargs):
        for index in range(5):
            await asyncio.sleep(0.03)
            yield AssistantMessageChunk(reasoning_content=f"r{index}")

    model = _build_model_with_stream(
        steady_stream,
        first_timeout=1.0,
        idle_timeout=0.1,
    )

    received = [chunk.reasoning_content async for chunk in model.stream(messages=[])]

    assert received == ["r0", "r1", "r2", "r3", "r4"]


@pytest.mark.asyncio
async def test_model_stream_consumer_time_does_not_count_against_idle_budget():
    async def two_token_stream(**kwargs):
        yield AssistantMessageChunk(content="a")
        yield AssistantMessageChunk(content="b")

    model = _build_model_with_stream(
        two_token_stream,
        first_timeout=1.0,
        idle_timeout=0.05,
    )
    received = []

    async for chunk in model.stream(messages=[]):
        received.append(chunk.content)
        await asyncio.sleep(0.1)

    assert received == ["a", "b"]


@pytest.mark.asyncio
async def test_model_invoke_applies_compaction_timeout_inside_compaction_scope():
    from openjiuwen.core.context_engine.context.compression_scope import context_compression_operation
    from openjiuwen.core.foundation.llm import AssistantMessage

    captured: list[dict] = []

    async def fake_invoke(**kwargs):
        captured.append(kwargs)
        return AssistantMessage(content="summary")

    model = Model(
        model_client_config=ModelClientConfig(
            client_provider=ProviderType.OpenAI,
            api_key="sk-test",
            api_base="https://api.openai.com/v1",
            verify_ssl=False,
            timeout=1800.0,
            compaction_timeout=300.0,
        ),
        model_config=ModelRequestConfig(model="mock-model"),
    )
    model._client.invoke = fake_invoke

    with context_compression_operation("op-compaction-1"):
        await model.invoke(messages=[])

    assert len(captured) == 1
    assert captured[0]["request_purpose"] == "compaction"
    assert captured[0]["timeout"] == 300.0


@pytest.mark.asyncio
async def test_model_invoke_does_not_apply_compaction_timeout_for_ordinary_calls():
    from openjiuwen.core.foundation.llm import AssistantMessage

    captured: list[dict] = []

    async def fake_invoke(**kwargs):
        captured.append(kwargs)
        return AssistantMessage(content="ok")

    model = Model(
        model_client_config=ModelClientConfig(
            client_provider=ProviderType.OpenAI,
            api_key="sk-test",
            api_base="https://api.openai.com/v1",
            verify_ssl=False,
            timeout=1800.0,
            compaction_timeout=300.0,
        ),
        model_config=ModelRequestConfig(model="mock-model"),
    )
    model._client.invoke = fake_invoke

    await model.invoke(messages=[])

    assert len(captured) == 1
    assert "request_purpose" not in captured[0]
    assert captured[0]["timeout"] is None


@pytest.mark.asyncio
async def test_model_invoke_respects_explicit_timeout_over_compaction_timeout():
    from openjiuwen.core.context_engine.context.compression_scope import context_compression_operation
    from openjiuwen.core.foundation.llm import AssistantMessage

    captured: list[dict] = []

    async def fake_invoke(**kwargs):
        captured.append(kwargs)
        return AssistantMessage(content="summary")

    model = Model(
        model_client_config=ModelClientConfig(
            client_provider=ProviderType.OpenAI,
            api_key="sk-test",
            api_base="https://api.openai.com/v1",
            verify_ssl=False,
            timeout=1800.0,
            compaction_timeout=300.0,
        ),
        model_config=ModelRequestConfig(model="mock-model"),
    )
    model._client.invoke = fake_invoke

    with context_compression_operation("op-compaction-2"):
        await model.invoke(messages=[], timeout=45.0)

    assert len(captured) == 1
    assert captured[0]["timeout"] == 45.0


@pytest.mark.asyncio
async def test_model_invoke_inherits_global_timeout_when_compaction_timeout_is_none():
    from openjiuwen.core.context_engine.context.compression_scope import context_compression_operation
    from openjiuwen.core.foundation.llm import AssistantMessage

    captured: list[dict] = []

    async def fake_invoke(**kwargs):
        captured.append(kwargs)
        return AssistantMessage(content="summary")

    model = Model(
        model_client_config=ModelClientConfig(
            client_provider=ProviderType.OpenAI,
            api_key="sk-test",
            api_base="https://api.openai.com/v1",
            verify_ssl=False,
            timeout=1800.0,
        ),
        model_config=ModelRequestConfig(model="mock-model"),
    )
    model._client.invoke = fake_invoke

    with context_compression_operation("op-compaction-3"):
        await model.invoke(messages=[])

    assert len(captured) == 1
    assert captured[0]["request_purpose"] == "compaction"
    assert captured[0]["timeout"] is None


@pytest.mark.asyncio
async def test_model_stream_does_not_apply_compaction_timeout_inside_compaction_scope():
    from openjiuwen.core.context_engine.context.compression_scope import context_compression_operation

    captured: list[dict] = []

    async def fake_stream(**kwargs):
        captured.append(kwargs)
        yield AssistantMessageChunk(content="summary")

    model = Model(
        model_client_config=ModelClientConfig(
            client_provider=ProviderType.OpenAI,
            api_key="sk-test",
            api_base="https://api.openai.com/v1",
            verify_ssl=False,
            timeout=1800.0,
            compaction_timeout=300.0,
            stream_first_chunk_timeout=300.0,
            stream_idle_timeout=60.0,
        ),
        model_config=ModelRequestConfig(model="mock-model"),
    )
    model._client.stream = fake_stream

    with context_compression_operation("op-compaction-stream"):
        chunks = [chunk.content async for chunk in model.stream(messages=[])]

    assert chunks == ["summary"]
    assert len(captured) == 1
    assert captured[0]["request_purpose"] == "compaction"
    assert captured[0]["timeout"] is None


@pytest.mark.asyncio
async def test_model_invoke_compaction_timeout_reaches_real_openai_adapter():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    from openjiuwen.core.context_engine.context.compression_scope import context_compression_operation
    from openjiuwen.core.foundation.llm import UserMessage

    sdk_calls: list[dict] = []

    async def fake_create(**kwargs):
        sdk_calls.append(kwargs)
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="ok", tool_calls=None),
                    finish_reason="stop",
                )
            ],
            usage=None,
        )

    fake_sdk_client = AsyncMock()
    fake_sdk_client.chat.completions.create = AsyncMock(side_effect=fake_create)

    model = Model(
        model_client_config=ModelClientConfig(
            client_provider=ProviderType.OpenAI,
            api_key="sk-test",
            api_base="https://api.openai.com/v1",
            verify_ssl=False,
            timeout=1800.0,
            compaction_timeout=300.0,
        ),
        model_config=ModelRequestConfig(model="mock-model"),
    )

    with patch.object(model._client, "_create_async_openai_client", return_value=fake_sdk_client):
        await model.invoke(messages=[UserMessage(content="ordinary chat")])
        with context_compression_operation("op-openai-adapter"):
            await model.invoke(messages=[UserMessage(content="compact history")])

    assert len(sdk_calls) == 2
    assert "timeout" not in sdk_calls[0]
    assert sdk_calls[1]["timeout"] == 300.0


class _LeaseRecorder:
    """Stub KVCacheModelHook capturing begin/end calls for teardown assertions."""

    def __init__(self):
        self.end_calls: list[bool] = []

    def install(self, monkeypatch):
        recorder = self

        class _StubHook:
            @staticmethod
            async def begin(model, request_kwargs, model_name):
                return ("runtime", "lease")

            @staticmethod
            async def end(runtime_lease, *, succeeded):
                recorder.end_calls.append(succeeded)

        monkeypatch.setattr("openjiuwen.core.foundation.llm.model.KVCacheModelHook", _StubHook)
        return recorder


class _ClosableStream:
    """Inner client stream whose explicit teardown is observable."""

    def __init__(self, *, first_content: str, stall_after_first: bool, on_close, on_second_next=None):
        self._first_content = first_content
        self._stall_after_first = stall_after_first
        self._on_close = on_close
        self._on_second_next = on_second_next
        self._emitted_first = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._emitted_first:
            self._emitted_first = True
            return AssistantMessageChunk(content=self._first_content)
        if self._on_second_next is not None:
            self._on_second_next()
        if self._stall_after_first:
            await asyncio.sleep(3600)
        raise StopAsyncIteration

    async def aclose(self):
        self._on_close()


@pytest.mark.asyncio
async def test_model_stream_natural_completion_releases_kv_cache_lease_as_succeeded(monkeypatch):
    close_calls: list[int] = []
    recorder = _LeaseRecorder().install(monkeypatch)

    def build_stream(**kwargs):
        return _ClosableStream(
            first_content="only",
            stall_after_first=False,
            on_close=lambda: close_calls.append(1),
        )

    model = _build_model_with_stream(build_stream)

    received = [chunk.content async for chunk in model.stream(messages=[])]

    assert received == ["only"]
    # Natural exhaustion must not force-close the underlying iterator...
    assert close_calls == []
    # ...but the KV-cache lease is still released, as succeeded.
    assert recorder.end_calls == [True]


@pytest.mark.asyncio
async def test_model_stream_cancellation_closes_stream_and_releases_kv_cache_lease(monkeypatch):
    close_calls: list[int] = []
    recorder = _LeaseRecorder().install(monkeypatch)
    second_next_started = asyncio.Event()

    def build_stream(**kwargs):
        return _ClosableStream(
            first_content="first",
            stall_after_first=True,
            on_close=lambda: close_calls.append(1),
            on_second_next=second_next_started.set,
        )

    model = _build_model_with_stream(build_stream)

    async def consume():
        async for _ in model.stream(messages=[]):
            pass

    task = asyncio.create_task(consume())
    await asyncio.wait_for(second_next_started.wait(), timeout=5.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Cancellation deterministically closes the inner stream iterator and
    # releases the KV-cache lease as failed.
    assert close_calls == [1]
    assert recorder.end_calls == [False]


@pytest.mark.asyncio
async def test_model_stream_consumer_abort_closes_stream_and_releases_kv_cache_lease(monkeypatch):
    close_calls: list[int] = []
    recorder = _LeaseRecorder().install(monkeypatch)

    def build_stream(**kwargs):
        return _ClosableStream(
            first_content="first",
            stall_after_first=True,
            on_close=lambda: close_calls.append(1),
        )

    model = _build_model_with_stream(build_stream)

    received = []
    stream = model.stream(messages=[])
    async for chunk in stream:
        received.append(chunk.content)
        break

    # Closing the aborted generator runs Model.stream's abort teardown: the
    # inner stream is closed first, then the lease is released as failed.
    await stream.aclose()

    assert received == ["first"]
    assert close_calls == [1]
    assert recorder.end_calls == [False]
