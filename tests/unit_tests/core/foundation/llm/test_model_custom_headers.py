# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from openjiuwen.core.foundation.llm import (
    Model,
    ModelClientConfig,
    ModelRequestConfig,
    ProviderType,
    UserMessage,
    init_model,
)
from openjiuwen.core.common.utils.hash_util import generate_key
from openjiuwen.core.single_agent.agents.react_agent import ReActAgentConfig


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


class TestModelCustomHeadersByEntry:
    async def _invoke_and_get_sent_headers(self, model: Model, request_headers=None) -> dict:
        mock_async_client = AsyncMock()
        mock_async_client.chat.completions.create = AsyncMock(return_value=_build_mock_response())

        invoke_kwargs = {}
        if request_headers is not None:
            invoke_kwargs["custom_headers"] = request_headers

        with patch.object(model._client, "_create_async_openai_client", return_value=mock_async_client):
            await model.invoke(messages=[UserMessage(content="hello")], **invoke_kwargs)

        sent_params = mock_async_client.chat.completions.create.call_args.kwargs
        sent_headers = sent_params.get("extra_headers", {})
        print(f"[debug] full outgoing headers: {sent_headers}")
        return sent_headers

    async def _stream_and_get_sent_headers(self, model: Model, request_headers=None) -> dict:
        chunk = MagicMock()
        chunk.choices = [MagicMock()]
        chunk.choices[0].delta = MagicMock()
        chunk.choices[0].delta.content = "hello"
        chunk.choices[0].delta.reasoning_content = None
        chunk.choices[0].delta.tool_calls = None
        chunk.choices[0].finish_reason = "stop"
        chunk.usage = None

        async def chunk_generator():
            yield chunk

        mock_async_client = AsyncMock()
        mock_async_client.chat.completions.create = AsyncMock(return_value=chunk_generator())

        stream_kwargs = {}
        if request_headers is not None:
            stream_kwargs["custom_headers"] = request_headers

        with patch.object(model._client, "_create_async_openai_client", return_value=mock_async_client):
            async for _ in model.stream(messages=[UserMessage(content="hello")], **stream_kwargs):
                pass

        sent_params = mock_async_client.chat.completions.create.call_args.kwargs
        sent_headers = sent_params.get("extra_headers", {})
        print(f"[debug] full outgoing headers: {sent_headers}")
        return sent_headers

    @pytest.mark.asyncio
    async def test_direct_model_constructor_sanitizes_custom_headers(self):
        model = Model(
            model_client_config=ModelClientConfig(
                client_provider=ProviderType.OpenAI,
                api_key="sk-test",
                api_base="https://api.openai.com/v1",
                verify_ssl=False,
                custom_headers={
                    "Token": "token-custom",
                    "UserID": "user-001",
                    "Content-Length": "blocked",
                    "X-None": None,
                    "": "empty-key",
                },
            ),
            model_config=ModelRequestConfig(model="gpt-4o-mini"),
        )

        sent_headers = await self._invoke_and_get_sent_headers(model)

        assert sent_headers == {
            "Token": "token-custom",
            "UserID": "user-001",
        }

    @pytest.mark.asyncio
    async def test_init_model_merges_request_custom_headers(self):
        model = init_model(
            provider=ProviderType.OpenAI.value,
            model_name="gpt-4o-mini",
            api_key="sk-test",
            api_base="https://api.openai.com/v1",
            verify_ssl=False,
            custom_headers={
                "Token": "token-init",
                "UserID": "user-init",
                "Host": "blocked",
            },
        )

        sent_headers = await self._invoke_and_get_sent_headers(
            model,
            request_headers={
                "token": "token-req",
                "UserID": "user-req",
                "Transfer-Encoding": "blocked",
                "Authorization": "Bearer blocked",
                "X-Empty": "",
            },
        )

        assert sent_headers == {
            "Token": "token-req",
            "UserID": "user-req",
        }

    @pytest.mark.asyncio
    async def test_headers_merge_is_case_insensitive_and_blocks_authorization(self):
        model = Model(
            model_client_config=ModelClientConfig(
                client_provider=ProviderType.OpenAI,
                api_key="sk-test",
                api_base="https://api.openai.com/v1",
                verify_ssl=False,
                custom_headers={
                    "X-Tenant": "tenant-config",
                    "Authorization": "Bearer blocked-config",
                },
            ),
            model_config=ModelRequestConfig(model="gpt-4o-mini"),
        )

        sent_headers = await self._invoke_and_get_sent_headers(
            model,
            request_headers={
                "x-tenant": "tenant-request",
                "userid": "user-request",
                "authorization": "Bearer blocked-request",
            },
        )

        assert sent_headers == {
            "X-Tenant": "tenant-request",
            "userid": "user-request",
        }

    @pytest.mark.asyncio
    async def test_react_agent_configure_model_client_propagates_custom_headers(self):
        config = ReActAgentConfig()
        config.configure_custom_headers(
            {
                "Token": "token-react",
                "UserID": "user-react",
                "Connection": "blocked",
            },
        )
        config.configure_model_client(
            provider=ProviderType.OpenAI.value,
            api_key="sk-test",
            api_base="https://api.openai.com/v1",
            model_name="gpt-4o-mini",
            verify_ssl=False,
        )
        model = Model(
            model_client_config=config.model_client_config,
            model_config=config.model_config_obj,
        )

        sent_headers = await self._invoke_and_get_sent_headers(
            model,
            request_headers={
                "UserID": "user-override",
                "X-Empty": None,
            },
        )

        assert sent_headers == {
            "Token": "token-react",
            "UserID": "user-override",
        }

    @pytest.mark.asyncio
    async def test_stream_injects_effective_headers(self):
        model = Model(
            model_client_config=ModelClientConfig(
                client_provider=ProviderType.OpenAI,
                api_key="sk-test",
                api_base="https://api.openai.com/v1",
                verify_ssl=False,
                custom_headers={"UserID": "user-cfg", "Host": "blocked"},
            ),
            model_config=ModelRequestConfig(model="gpt-4o-mini"),
        )

        sent_headers = await self._stream_and_get_sent_headers(
            model,
            request_headers={"UserID": "user-req", "Connection": "blocked"},
        )

        assert sent_headers == {"UserID": "user-req"}

    @pytest.mark.asyncio
    async def test_invoke_reads_live_custom_headers_after_rotation(self):
        model = Model(
            model_client_config=ModelClientConfig(
                client_provider=ProviderType.OpenAI,
                api_key="sk-test",
                api_base="https://api.openai.com/v1",
                verify_ssl=False,
                custom_headers={"X-Credential": "stale"},
            ),
            model_config=ModelRequestConfig(model="gpt-4o-mini"),
        )

        stale_headers = await self._invoke_and_get_sent_headers(model)
        assert stale_headers["X-Credential"] == "stale"

        # Hosts refresh a rotated credential in place on a cached client;
        # the next request must not keep using the construction-time snapshot.
        model._client.model_client_config.custom_headers = {"X-Credential": "live"}

        live_headers = await self._invoke_and_get_sent_headers(model)
        assert live_headers["X-Credential"] == "live"

    @pytest.mark.asyncio
    async def test_stream_reads_live_custom_headers_after_rotation(self):
        model = Model(
            model_client_config=ModelClientConfig(
                client_provider=ProviderType.OpenAI,
                api_key="sk-test",
                api_base="https://api.openai.com/v1",
                verify_ssl=False,
                custom_headers={"X-Credential": "stale"},
            ),
            model_config=ModelRequestConfig(model="gpt-4o-mini"),
        )

        stale_headers = await self._stream_and_get_sent_headers(model)
        assert stale_headers["X-Credential"] == "stale"

        model._client.model_client_config.custom_headers = {"X-Credential": "live"}

        live_headers = await self._stream_and_get_sent_headers(model)
        assert live_headers["X-Credential"] == "live"

    @pytest.mark.asyncio
    async def test_invoke_after_headers_cleared_drops_stale_headers(self):
        model = Model(
            model_client_config=ModelClientConfig(
                client_provider=ProviderType.OpenAI,
                api_key="sk-test",
                api_base="https://api.openai.com/v1",
                verify_ssl=False,
                custom_headers={"X-Credential": "stale"},
            ),
            model_config=ModelRequestConfig(model="gpt-4o-mini"),
        )

        stale_headers = await self._invoke_and_get_sent_headers(model)
        assert stale_headers["X-Credential"] == "stale"

        # Clearing the live config must also clear the construction-time
        # snapshot; otherwise a host that removes a credential keeps sending it.
        model._client.model_client_config.custom_headers = None

        cleared_headers = await self._invoke_and_get_sent_headers(model)
        assert "X-Credential" not in cleared_headers

    @pytest.mark.asyncio
    async def test_invoke_rebuilds_case_variant_custom_headers(self):
        model = Model(
            model_client_config=ModelClientConfig(
                client_provider=ProviderType.OpenAI,
                api_key="sk-test",
                api_base="https://api.openai.com/v1",
                verify_ssl=False,
                custom_headers={"X-Credential": "stale"},
            ),
            model_config=ModelRequestConfig(model="gpt-4o-mini"),
        )

        await self._invoke_and_get_sent_headers(model)

        # Rotation may rewrite the header with different casing; the rebuild
        # must reflect the live key, not keep the old one alongside it.
        model._client.model_client_config.custom_headers = {"x-credential": "live"}

        live_headers = await self._invoke_and_get_sent_headers(model)
        assert live_headers == {"x-credential": "live"}


class TestSiblingProviderLiveHeaders:
    """The live-custom_headers contract applies to every provider channel.

    Anthropic / OpenAI-account clients cache long-lived connections exactly
    like the OpenAI client, so credential rotation must rebuild their
    config-level headers per request too — otherwise the 401 fix only works
    on the OpenAI path.
    """

    @staticmethod
    def _anthropic_text_response() -> MagicMock:
        text_block = MagicMock()
        text_block.type = "text"
        text_block.text = "ok"
        response = MagicMock()
        response.content = [text_block]
        response.usage = MagicMock()
        response.stop_reason = "end_turn"
        return response

    @staticmethod
    def _empty_anthropic_event_stream() -> object:
        class _EmptyEventStream:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc_info):
                return False

            def __aiter__(self):
                return self

            async def __anext__(self):
                raise StopAsyncIteration

        return _EmptyEventStream()

    @pytest.mark.asyncio
    async def test_anthropic_invoke_reads_live_custom_headers_after_rotation(self):
        model = Model(
            model_client_config=ModelClientConfig(
                client_provider=ProviderType.Anthropic,
                api_key="sk-test",
                api_base="https://api.anthropic.com",
                verify_ssl=False,
                custom_headers={"X-Credential": "stale"},
            ),
            model_config=ModelRequestConfig(model="claude-3-5-sonnet"),
        )

        mock_async_client = AsyncMock()
        mock_async_client.messages.create = AsyncMock(
            return_value=self._anthropic_text_response()
        )

        with patch.object(
            model._client, "_create_async_anthropic_client", return_value=mock_async_client
        ):
            await model.invoke(messages=[UserMessage(content="hello")])

        stale_headers = mock_async_client.messages.create.call_args.kwargs.get(
            "extra_headers", {}
        )
        assert stale_headers["X-Credential"] == "stale"

        # Hosts refresh a rotated credential in place on a cached client.
        model._client.model_client_config.custom_headers = {"X-Credential": "live"}

        with patch.object(
            model._client, "_create_async_anthropic_client", return_value=mock_async_client
        ):
            await model.invoke(messages=[UserMessage(content="hello")])

        live_headers = mock_async_client.messages.create.call_args.kwargs.get(
            "extra_headers", {}
        )
        assert live_headers["X-Credential"] == "live"

    @pytest.mark.asyncio
    async def test_anthropic_stream_reads_live_custom_headers_after_rotation(self):
        model = Model(
            model_client_config=ModelClientConfig(
                client_provider=ProviderType.Anthropic,
                api_key="sk-test",
                api_base="https://api.anthropic.com",
                verify_ssl=False,
                custom_headers={"X-Credential": "stale"},
            ),
            model_config=ModelRequestConfig(model="claude-3-5-sonnet"),
        )

        mock_async_client = AsyncMock()
        mock_async_client.messages.stream = MagicMock(
            return_value=self._empty_anthropic_event_stream()
        )

        with patch.object(
            model._client, "_create_async_anthropic_client", return_value=mock_async_client
        ):
            async for _ in model.stream(messages=[UserMessage(content="hello")]):
                break

        stale_headers = mock_async_client.messages.stream.call_args.kwargs.get(
            "extra_headers", {}
        )
        assert stale_headers["X-Credential"] == "stale"

        model._client.model_client_config.custom_headers = {"X-Credential": "live"}

        with patch.object(
            model._client, "_create_async_anthropic_client", return_value=mock_async_client
        ):
            async for _ in model.stream(messages=[UserMessage(content="hello")]):
                break

        live_headers = mock_async_client.messages.stream.call_args.kwargs.get(
            "extra_headers", {}
        )
        assert live_headers["X-Credential"] == "live"

    def test_openai_account_request_headers_read_live_custom_headers(self):
        from openjiuwen.core.foundation.llm.model_clients.openai_account_model_client import (
            OpenAIAccountModelClient,
        )

        client = OpenAIAccountModelClient(
            model_config=ModelRequestConfig(model="gpt-5"),
            model_client_config=ModelClientConfig(
                client_provider=ProviderType.OpenAIAccount,
                api_key="sk-test",
                api_base="https://api.openai.com/v1",
                verify_ssl=False,
                custom_headers={"X-Credential": "stale"},
            ),
        )

        assert client._request_headers(None)["X-Credential"] == "stale"

        # Same rotation contract: the header path must read the live config.
        client.model_client_config.custom_headers = {"X-Credential": "live"}

        assert client._request_headers(None)["X-Credential"] == "live"


def test_model_fingerprint_stays_stable_with_different_custom_headers():
    cfg1 = ModelClientConfig(
        client_provider=ProviderType.OpenAI,
        api_key="sk-test",
        api_base="https://api.openai.com/v1",
        custom_headers={"Token": "token-a", "UserID": "user-a"},
    )
    cfg2 = ModelClientConfig(
        client_provider=ProviderType.OpenAI,
        api_key="sk-test",
        api_base="https://api.openai.com/v1",
        custom_headers={"Token": "token-b", "UserID": "user-b"},
    )

    key1 = generate_key(cfg1.api_key, cfg1.api_base, cfg1.client_provider.value)
    key2 = generate_key(cfg2.api_key, cfg2.api_base, cfg2.client_provider.value)

    assert key1 == key2
