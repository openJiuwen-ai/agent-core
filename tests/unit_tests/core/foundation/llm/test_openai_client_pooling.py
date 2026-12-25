# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tests for OpenAIModelClient shared/cached AsyncOpenAI client lifecycle."""

import asyncio
import threading
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from openjiuwen.core.foundation.llm import (
    Model,
    ModelClientConfig,
    ModelRequestConfig,
    ProviderType,
    UserMessage,
)
from openjiuwen.core.foundation.llm.model_clients.openai_model_client import OpenAIModelClient


def _build_mock_response(content: str = "ok") -> MagicMock:
    response = MagicMock()
    response.choices = [MagicMock()]
    response.choices[0].message = MagicMock()
    response.choices[0].message.content = content
    response.choices[0].message.tool_calls = None
    response.choices[0].message.reasoning_content = None
    response.choices[0].finish_reason = "stop"
    response.usage = MagicMock()
    response.usage.prompt_tokens = 5
    response.usage.completion_tokens = 3
    response.usage.total_tokens = 8
    response.usage.prompt_tokens_details = None
    return response


def _make_model(use_shared: bool = True) -> Model:
    return Model(
        model_client_config=ModelClientConfig(
            client_provider=ProviderType.OpenAI,
            api_key="sk-test",
            api_base="https://api.openai.com/v1",
            verify_ssl=False,
            use_shared_llm_http_client=use_shared,
        ),
        model_config=ModelRequestConfig(model="gpt-4o-mini"),
    )


def _mock_async_client() -> AsyncMock:
    mc = AsyncMock()
    mc.is_closed = MagicMock(return_value=False)
    mc.chat.completions.create = AsyncMock(return_value=_build_mock_response())
    return mc


@pytest.fixture(autouse=True)
def _clear_client_cache():
    OpenAIModelClient._client_cache.clear()
    yield
    OpenAIModelClient._client_cache.clear()


def test_sdk_client_is_created_with_max_retries_zero_even_when_config_sets_it():
    model = _make_model(use_shared=False)
    model._client.model_client_config.max_retries = 3
    with (
        patch(
            "openjiuwen.core.foundation.llm.model_clients.openai_model_client.create_encoding_aware_openai_client"
        ) as openai_cls,
        patch(
            "openjiuwen.core.foundation.llm.model_clients.openai_model_client.httpx.AsyncClient",
            return_value=MagicMock(),
        ),
    ):
        model._client._build_async_openai_client()
    assert openai_cls.call_args.kwargs["max_retries"] == 0
    assert ModelClientConfig(
        client_provider=ProviderType.OpenAI,
        api_key="sk-test",
        api_base="https://api.openai.com/v1",
    ).max_retries == 0


class TestSharedClientPooling:
    @pytest.mark.asyncio
    async def test_shared_client_is_built_once_and_reused_without_hot_path_close(self):
        model = _make_model(use_shared=True)
        client = model._client

        mock_async_client = _mock_async_client()
        build_mock = MagicMock(return_value=mock_async_client)
        with patch.object(client, "_build_async_openai_client", build_mock):
            await model.invoke(messages=[UserMessage(content="hi")])
            await model.invoke(messages=[UserMessage(content="hi again")])

        # Built once, reused for the second call.
        assert build_mock.call_count == 1
        assert mock_async_client.chat.completions.create.call_count == 2
        # Never closed on the hot path.
        assert mock_async_client.close.call_count == 0

    @pytest.mark.asyncio
    async def test_per_request_timeout_forwarded_without_rebuilding_client(self):
        model = _make_model(use_shared=True)
        client = model._client

        mock_async_client = _mock_async_client()
        build_mock = MagicMock(return_value=mock_async_client)
        with patch.object(client, "_build_async_openai_client", build_mock):
            await model.invoke(messages=[UserMessage(content="hi")], timeout=12.5)

        assert build_mock.call_count == 1
        sent_kwargs = mock_async_client.chat.completions.create.call_args.kwargs
        assert sent_kwargs["timeout"] == 12.5

    @pytest.mark.asyncio
    async def test_aclose_closes_cached_clients_and_clears_cache(self):
        model = _make_model(use_shared=True)
        client = model._client

        mock_async_client = _mock_async_client()
        build_mock = MagicMock(return_value=mock_async_client)
        with patch.object(client, "_build_async_openai_client", build_mock):
            await model.invoke(messages=[UserMessage(content="hi")])

        assert OpenAIModelClient._client_cache.snapshot()

        await OpenAIModelClient.aclose()

        assert mock_async_client.close.call_count == 1
        assert OpenAIModelClient._client_cache.snapshot() == {}


class TestAcloseConnections:
    def _cfg(self, api_base: str) -> ModelClientConfig:
        return ModelClientConfig(
            client_provider=ProviderType.OpenAI,
            api_key="sk-test",
            api_base=api_base,
            verify_ssl=False,
        )

    @pytest.mark.asyncio
    async def test_aclose_connections_closes_only_given(self):
        cfg_keep = self._cfg("https://api.openai.com/v1")
        cfg_drop = self._cfg("https://old.example.com/v1")
        keep_client, drop_client = _mock_async_client(), _mock_async_client()
        OpenAIModelClient._client_cache.get_or_create(OpenAIModelClient.connection_key(cfg_keep), lambda: keep_client)
        OpenAIModelClient._client_cache.get_or_create(OpenAIModelClient.connection_key(cfg_drop), lambda: drop_client)

        await OpenAIModelClient.aclose_connections([cfg_drop])

        # Only the targeted connection is closed; the untouched one stays.
        assert drop_client.close.call_count == 1
        assert keep_client.close.call_count == 0
        assert OpenAIModelClient.connection_key(cfg_keep) in OpenAIModelClient._client_cache.snapshot()
        assert OpenAIModelClient.connection_key(cfg_drop) not in OpenAIModelClient._client_cache.snapshot()


class TestFallbackClient:
    @pytest.mark.asyncio
    async def test_fallback_builds_and_closes_client_per_request(self):
        model = _make_model(use_shared=False)
        client = model._client

        built = []

        def fake_build(timeout=None):
            mc = _mock_async_client()
            built.append(mc)
            return mc

        with patch.object(client, "_build_async_openai_client", side_effect=fake_build):
            await model.invoke(messages=[UserMessage(content="hi")])
            await model.invoke(messages=[UserMessage(content="hi again")])

        # A fresh client per request, each closed after use.
        assert len(built) == 2
        assert all(mc.close.call_count == 1 for mc in built)
        # Shared cache stays empty in fallback mode.
        assert OpenAIModelClient._client_cache.snapshot() == {}

@pytest.mark.asyncio
async def test_shared_chat_client_isolated_by_event_loop():
    """The same connection identity reuses clients only within its owner loop."""
    model = _make_model()
    first = model._client._create_async_openai_client()
    assert model._client._create_async_openai_client() is first

    async def acquire_twice():
        second = model._client._create_async_openai_client()
        assert model._client._create_async_openai_client() is second
        await OpenAIModelClient.aclose_current_loop()
        assert second.is_closed()
        return second

    second = await asyncio.to_thread(lambda: asyncio.run(acquire_twice()))
    try:
        assert second is not first
        assert not first.is_closed()
    finally:
        await OpenAIModelClient.aclose()


@pytest.mark.asyncio
async def test_close_connection_identity_on_all_owner_loops():
    """Config eviction closes matching clients on each loop and preserves other identities."""
    model = _make_model()
    current_client = model._client._create_async_openai_client()
    other_config = model.model_client_config.model_copy(update={"api_key": "other-test-key"})
    other_model = Model(
        model_client_config=other_config,
        model_config=ModelRequestConfig(model="gpt-4o-mini"),
    )
    untouched = other_model._client._create_async_openai_client()

    owner = asyncio.new_event_loop()
    thread = threading.Thread(target=owner.run_forever, daemon=True)
    thread.start()
    closed_on = []

    async def acquire():
        client = model._client._create_async_openai_client()
        original_close = client.close

        async def record_close():
            closed_on.append(asyncio.get_running_loop())
            await original_close()

        client.close = record_close
        return client

    try:
        worker_client = await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(acquire(), owner))
        await OpenAIModelClient.aclose_connections([model.model_client_config])

        async def wait_for_close():
            async with asyncio.timeout(5):
                while not worker_client.is_closed():
                    await asyncio.sleep(0.01)

        await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(wait_for_close(), owner))
        assert current_client.is_closed()
        assert closed_on == [owner]
        assert not untouched.is_closed()
        assert other_model._client._create_async_openai_client() is untouched
    finally:
        await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(OpenAIModelClient.aclose_current_loop(), owner))
        owner.call_soon_threadsafe(owner.stop)
        await asyncio.to_thread(thread.join)
        owner.close()
        await OpenAIModelClient.aclose_current_loop()

@pytest.mark.asyncio
async def test_cancelled_eviction_still_dispatches_close_to_other_owner():
    model = _make_model()
    main_client = model._client._create_async_openai_client()
    local_started = asyncio.Event()
    release_local = asyncio.Event()
    remote_closed = threading.Event()
    original_close = main_client.close

    async def block_local_close():
        local_started.set()
        await release_local.wait()
        await original_close()

    main_client.close = block_local_close
    owner = asyncio.new_event_loop()
    thread = threading.Thread(target=owner.run_forever, daemon=True)
    thread.start()

    async def acquire():
        client = model._client._create_async_openai_client()
        original_remote_close = client.close

        async def record_remote_close():
            await original_remote_close()
            remote_closed.set()

        client.close = record_remote_close

    try:
        await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(acquire(), owner))
        closing = asyncio.create_task(OpenAIModelClient.aclose())
        await asyncio.wait_for(local_started.wait(), 5)
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
        assert await asyncio.to_thread(remote_closed.wait, 2)
    finally:
        release_local.set()
        await OpenAIModelClient.aclose_current_loop()
        await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(OpenAIModelClient.aclose_current_loop(), owner))
        owner.call_soon_threadsafe(owner.stop)
        await asyncio.to_thread(thread.join)
        owner.close()
