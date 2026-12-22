# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import asyncio
import re
from unittest.mock import AsyncMock

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.llm import (
    AssistantMessageChunk,
    Model,
    ModelClientConfig,
    ModelRequestConfig,
    ProviderType,
)
from openjiuwen.core.foundation.llm.call_scope import get_current_llm_call_id
from openjiuwen.core.runner.callback.events import LLMCallEvents


@pytest.mark.asyncio
@pytest.mark.parametrize("first_timeout", [None, 180])
async def test_inner_timeout_stays_request_timeout(first_timeout):
    async def upstream(**kwargs):
        raise TimeoutError("transport expired")
        yield

    model = _build_model_with_stream(upstream, first_timeout=first_timeout)
    with pytest.raises(BaseError) as error:
        async for _ in model.stream(messages=[]):
            pass
    assert error.value.details["stage"] == "request"
    assert "stage=first_chunk" not in str(error.value)
    assert isinstance(error.value.__cause__, TimeoutError)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [ValueError, asyncio.CancelledError])
async def test_stream_cleanup_error_does_not_replace_frame_timeout(failure):
    class Stream:
        def __aiter__(self):
            return self

        async def __anext__(self):
            await asyncio.Event().wait()

        async def aclose(self):
            raise failure("cleanup failed")

    model = _build_model_with_stream(lambda **kwargs: Stream(), first_timeout=0.01)
    with pytest.raises(BaseError, match="stage=first_chunk") as error:
        async for _ in model.stream(messages=[]):
            pass
    assert isinstance(error.value.__cause__, TimeoutError)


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
async def test_stream_chunk_completion_does_not_swallow_external_cancel():
    reader = asyncio.current_task()
    closed = []

    async def stream(**kwargs):
        try:
            # Cancel immediately after a chunk becomes available. wait_for's
            # completed-child branch used to consume this cancellation.
            asyncio.get_running_loop().call_soon(reader.cancel)
            yield AssistantMessageChunk(content="first")
            await asyncio.sleep(0)
            yield AssistantMessageChunk(content="must-not-arrive")
        finally:
            closed.append(True)

    model = _build_model_with_stream(stream)
    received = []
    with pytest.raises(asyncio.CancelledError):
        async for chunk in model.stream(messages=[]):
            received.append(chunk.content)
    reader.uncancel()  # This test deliberately cancelled its own pytest task.
    assert "must-not-arrive" not in received
    assert closed == [True]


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
    assert "stage=first_chunk" in message
    assert "chunk_count=0" in message
    assert "first_chunk_elapsed=" in message
    assert "total_elapsed=" in message
    assert "model=mock-model" in message
    details = exc_info.value.details
    assert details["call_id"] and details["stage"] == "first_chunk"
    assert details["model"] == "mock-model" and details["chunk_count"] == 0
    assert details["elapsed_seconds"] >= details["timeout_seconds"] == 0.01
    assert details["error_code"] == exc_info.value.code
    assert "model_error_code" not in details
    assert details["context_usage_percent"] is None


@pytest.mark.asyncio
async def test_timeout_retains_call_id_without_emitting_success(monkeypatch):
    seen_ids = []
    closed = []
    events = []

    async def capture(event, **kwargs):
        events.append((event, get_current_llm_call_id()))

    async def slow_stream(**kwargs):
        try:
            seen_ids.append(get_current_llm_call_id())
            yield AssistantMessageChunk(content="first")
            await asyncio.sleep(1)
        finally:
            closed.append(True)

    monkeypatch.setattr(
        "openjiuwen.core.foundation.llm.model.trigger", AsyncMock(side_effect=capture)
    )
    model = _build_model_with_stream(slow_stream, idle_timeout=0.01)
    previous_id = get_current_llm_call_id()
    received = []
    with pytest.raises(BaseError, match="stage=idle_chunk") as error:
        async for chunk in model.stream(messages=[]):
            received.append(chunk.content)

    assert received == ["first"]
    assert closed == [True]
    assert error.value.details["call_id"] == seen_ids[0]
    assert error.value.details["chunk_count"] == 1
    assert seen_ids[0]
    assert events == [(LLMCallEvents.LLM_CALL_ERROR, seen_ids[0])]
    assert get_current_llm_call_id() == previous_id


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
    assert "stage=idle_chunk" in message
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
async def test_invoke_timeout_survives_task_failure():
    from types import SimpleNamespace
    from openjiuwen.core.controller.modules.task_scheduler import TaskScheduler

    model = _build_model_with_stream(None)
    model._client.invoke = AsyncMock(side_effect=TimeoutError("request expired"))
    scheduler = object.__new__(TaskScheduler)
    scheduler._config = SimpleNamespace(task_timeout=2)
    scheduler._submit_event = asyncio.Event()
    scheduler._lock = asyncio.Lock()
    scheduler._running_tasks = {}
    scheduler._task_manager = SimpleNamespace(update_task_status=AsyncMock())
    scheduler._publish_task_event = AsyncMock()

    async def call(*args):
        await model.invoke(messages=[], timeout=1)

    scheduler.execute_task = call
    scheduler._ensure_session_completion_signal = AsyncMock()
    await scheduler._execute_task_wrapper("task", SimpleNamespace(get_session_id=lambda: "s"))
    payload = scheduler._publish_task_event.await_args.args[-1].payload
    assert "181001" in payload.data[0].text
    details = payload.metadata["error_details"]
    assert details["stage"] == "request" and details["timeout_seconds"] == 1
    assert details["error_code"] == 181001
    assert "model_error_code" not in details
    assert details["call_id"]


@pytest.mark.asyncio
async def test_external_cancel_during_frame_cleanup_propagates():
    closing = asyncio.Event()

    class Stream:
        def __aiter__(self):
            return self

        async def __anext__(self):
            await asyncio.Event().wait()

        async def aclose(self):
            closing.set()
            await asyncio.Event().wait()

    model = _build_model_with_stream(lambda **kwargs: Stream(), first_timeout=0.01)
    task = asyncio.create_task(anext(model.stream(messages=[])))
    await asyncio.wait_for(closing.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
