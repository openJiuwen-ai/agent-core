# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tests for OpenAIModelClient shared/cached AsyncOpenAI client lifecycle."""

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


class _EmptyOpenAIStream:
    def __aiter__(self):
        return self

    async def __anext__(self):
        raise StopAsyncIteration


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


def _make_model(use_shared: bool = True, timeout: float = None, extensions: dict = None) -> Model:
    config_kwargs = {
        "client_provider": ProviderType.OpenAI,
        "api_key": "sk-test",
        "api_base": "https://api.openai.com/v1",
        "verify_ssl": False,
        "use_shared_llm_http_client": use_shared,
    }
    if timeout is not None:
        config_kwargs["timeout"] = timeout
    if extensions is not None:
        config_kwargs["extensions"] = extensions
    return Model(
        model_client_config=ModelClientConfig(**config_kwargs),
        model_config=ModelRequestConfig(model="gpt-4o-mini"),
    )


def _mock_async_client() -> AsyncMock:
    mc = AsyncMock()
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
    async def test_shared_client_uses_each_config_timeout_for_invoke_and_stream(self):
        first = _make_model(timeout=25.0)
        second = _make_model(timeout=1800.0)
        client = first._client
        mock_async_client = _mock_async_client()
        mock_async_client.chat.completions.create = AsyncMock(
            side_effect=[_build_mock_response(), _build_mock_response(), _EmptyOpenAIStream()]
        )

        with patch.object(client, "_build_async_openai_client", return_value=mock_async_client) as build_mock:
            await first.invoke(messages=[UserMessage(content="probe")])
            await second.invoke(messages=[UserMessage(content="long request")])
            [chunk async for chunk in second.stream(messages=[UserMessage(content="long stream")])]

        assert build_mock.call_count == 1
        assert first._client._client_cache[first._client._client_cache_key()] is mock_async_client
        assert second._client._create_async_openai_client() is mock_async_client
        sent_timeouts = [call.kwargs["timeout"] for call in mock_async_client.chat.completions.create.call_args_list]
        assert sent_timeouts == [25.0, 1800.0, 1800.0]

    @pytest.mark.asyncio
    async def test_explicit_timeout_overrides_config_timeout_for_invoke_and_stream(self):
        first = _make_model(timeout=25.0)
        second = _make_model(timeout=1800.0)
        client = first._client
        mock_async_client = _mock_async_client()
        mock_async_client.chat.completions.create = AsyncMock(
            side_effect=[_build_mock_response(), _build_mock_response(), _EmptyOpenAIStream()]
        )

        with patch.object(client, "_build_async_openai_client", return_value=mock_async_client) as build_mock:
            await first.invoke(messages=[UserMessage(content="probe")])
            await second.invoke(messages=[UserMessage(content="override")], timeout=12.0)
            [chunk async for chunk in second.stream(messages=[UserMessage(content="override stream")], timeout=12.0)]

        assert build_mock.call_count == 1
        sent_timeouts = [call.kwargs["timeout"] for call in mock_async_client.chat.completions.create.call_args_list]
        assert sent_timeouts == [25.0, 12.0, 12.0]

    @pytest.mark.asyncio
    async def test_kv_cache_management_uses_config_timeout_on_shared_client(self):
        first = _make_model(
            timeout=25.0,
            extensions={"kv_cache": {"mode": "affinity"}},
        )
        second = _make_model(
            timeout=1800.0,
            extensions={"kv_cache": {"mode": "affinity"}},
        )
        client = first._client
        mock_async_client = _mock_async_client()
        mock_async_client.chat.completions.create = AsyncMock(
            return_value={
                "agent_hint_response": {
                    "edit_results": [{"type": "evict", "op_status": True}],
                },
            }
        )

        with patch.object(client, "_build_async_openai_client", return_value=mock_async_client) as build_mock:
            assert await first.evict_kvc(session_id="sess", parent_session_id="parent") is True
            assert await second.evict_kvc(session_id="sess", parent_session_id="parent") is True

        assert build_mock.call_count == 1
        sent_timeouts = [call.kwargs["timeout"] for call in mock_async_client.chat.completions.create.call_args_list]
        assert sent_timeouts == [25.0, 1800.0]

    @pytest.mark.asyncio
    async def test_aclose_closes_cached_clients_and_clears_cache(self):
        model = _make_model(use_shared=True)
        client = model._client

        mock_async_client = _mock_async_client()
        build_mock = MagicMock(return_value=mock_async_client)
        with patch.object(client, "_build_async_openai_client", build_mock):
            await model.invoke(messages=[UserMessage(content="hi")])

        assert OpenAIModelClient._client_cache

        await OpenAIModelClient.aclose()

        assert mock_async_client.close.call_count == 1
        assert OpenAIModelClient._client_cache == {}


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
        keep_client, drop_client = AsyncMock(), AsyncMock()
        OpenAIModelClient._client_cache[OpenAIModelClient.connection_key(cfg_keep)] = keep_client
        OpenAIModelClient._client_cache[OpenAIModelClient.connection_key(cfg_drop)] = drop_client

        await OpenAIModelClient.aclose_connections([cfg_drop])

        # Only the targeted connection is closed; the untouched one stays.
        assert drop_client.close.call_count == 1
        assert keep_client.close.call_count == 0
        assert OpenAIModelClient.connection_key(cfg_keep) in OpenAIModelClient._client_cache
        assert OpenAIModelClient.connection_key(cfg_drop) not in OpenAIModelClient._client_cache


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
        assert OpenAIModelClient._client_cache == {}
