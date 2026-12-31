# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tests for AnthropicModelClient shared/cached AsyncAnthropic client lifecycle."""

import asyncio
import gc
import http.server
import json
import threading
import weakref
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from openjiuwen.core.foundation.llm import (
    Model,
    ModelClientConfig,
    ModelRequestConfig,
    ProviderType,
    UserMessage,
)
from openjiuwen.core.foundation.llm.model_clients.anthropic_model_client import AnthropicModelClient
from openjiuwen.core.foundation.llm.schema.config import LLMAuthMode


class _EmptyAnthropicStream:
    response = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    def __aiter__(self):
        return self

    async def __anext__(self):
        raise StopAsyncIteration


def _build_mock_anthropic_response(text: str = "ok") -> MagicMock:
    block = MagicMock()
    block.type = "text"
    block.text = text
    resp = MagicMock()
    resp.content = [block]
    resp.usage = None
    resp.stop_reason = "end_turn"
    return resp


def _make_model(use_shared: bool = True, timeout: float = None) -> Model:
    config_kwargs = {
        "client_provider": ProviderType.Anthropic,
        "api_key": "sk-ant",
        "api_base": "https://api.anthropic.com",
        "verify_ssl": False,
        "use_shared_llm_http_client": use_shared,
    }
    if timeout is not None:
        config_kwargs["timeout"] = timeout
    return Model(
        model_client_config=ModelClientConfig(**config_kwargs),
        model_config=ModelRequestConfig(model="claude-opus-4"),
    )


def _mock_async_client() -> AsyncMock:
    mc = AsyncMock()
    mc.is_closed = MagicMock(return_value=False)
    mc.messages.create = AsyncMock(return_value=_build_mock_anthropic_response())
    return mc


@pytest.fixture(autouse=True)
def _clear_client_cache():
    AnthropicModelClient._client_cache.clear()
    yield
    AnthropicModelClient._client_cache.clear()


class TestSharedClientPooling:
    @pytest.mark.asyncio
    async def test_shared_client_is_built_once_and_reused_without_hot_path_close(self):
        model = _make_model(use_shared=True)
        client = model._client

        mock_async_client = _mock_async_client()
        build_mock = MagicMock(return_value=mock_async_client)
        with patch.object(client, "_build_async_anthropic_client", build_mock):
            await model.invoke(messages=[UserMessage(content="hi")])
            await model.invoke(messages=[UserMessage(content="hi again")])

        assert build_mock.call_count == 1
        assert mock_async_client.messages.create.call_count == 2
        assert mock_async_client.close.call_count == 0

    @pytest.mark.asyncio
    async def test_per_request_timeout_forwarded_without_rebuilding_client(self):
        model = _make_model(use_shared=True)
        client = model._client

        mock_async_client = _mock_async_client()
        build_mock = MagicMock(return_value=mock_async_client)
        with patch.object(client, "_build_async_anthropic_client", build_mock):
            await model.invoke(messages=[UserMessage(content="hi")], timeout=15.0)

        assert build_mock.call_count == 1
        assert mock_async_client.messages.create.call_args.kwargs["timeout"] == 15.0

    @pytest.mark.asyncio
    async def test_shared_client_uses_each_config_timeout_for_invoke_and_stream(self):
        first = _make_model(timeout=25.0)
        second = _make_model(timeout=1800.0)
        client = first._client
        mock_async_client = _mock_async_client()
        mock_async_client.messages.create = AsyncMock(
            side_effect=[_build_mock_anthropic_response(), _build_mock_anthropic_response()]
        )
        mock_async_client.messages.stream = MagicMock(
            return_value=_EmptyAnthropicStream()
        )

        with patch.object(client, "_build_async_anthropic_client", return_value=mock_async_client) as build_mock:
            await first.invoke(messages=[UserMessage(content="probe")])
            await second.invoke(messages=[UserMessage(content="long request")])
            [chunk async for chunk in second.stream(messages=[UserMessage(content="long stream")])]

        assert build_mock.call_count == 1
        assert first._client._client_cache.snapshot()[first._client._client_cache_key()] is mock_async_client
        assert second._client._create_async_anthropic_client() is mock_async_client
        sent_invoke_timeout = [
            call.kwargs["timeout"] for call in mock_async_client.messages.create.call_args_list
        ]
        assert sent_invoke_timeout == [25.0, 1800.0]
        assert mock_async_client.messages.stream.call_args.kwargs["timeout"] == 1800.0

    @pytest.mark.asyncio
    async def test_explicit_timeout_overrides_config_timeout_for_invoke_and_stream(self):
        first = _make_model(timeout=25.0)
        second = _make_model(timeout=1800.0)
        client = first._client
        mock_async_client = _mock_async_client()
        mock_async_client.messages.create = AsyncMock(
            side_effect=[_build_mock_anthropic_response(), _build_mock_anthropic_response()]
        )
        mock_async_client.messages.stream = MagicMock(
            return_value=_EmptyAnthropicStream()
        )

        with patch.object(client, "_build_async_anthropic_client", return_value=mock_async_client) as build_mock:
            await first.invoke(messages=[UserMessage(content="probe")])
            await second.invoke(messages=[UserMessage(content="override")], timeout=12.0)
            [chunk async for chunk in second.stream(messages=[UserMessage(content="override stream")], timeout=12.0)]

        assert build_mock.call_count == 1
        sent_invoke_timeout = [
            call.kwargs["timeout"] for call in mock_async_client.messages.create.call_args_list
        ]
        assert sent_invoke_timeout == [25.0, 12.0]
        assert mock_async_client.messages.stream.call_args.kwargs["timeout"] == 12.0

    @pytest.mark.asyncio
    async def test_aclose_closes_cached_clients_and_clears_cache(self):
        model = _make_model(use_shared=True)
        client = model._client

        mock_async_client = _mock_async_client()
        replacement = _mock_async_client()
        build_mock = MagicMock(side_effect=[mock_async_client, replacement])
        with patch.object(client, "_build_async_anthropic_client", build_mock):
            await model.invoke(messages=[UserMessage(content="hi")])
            assert AnthropicModelClient._client_cache.snapshot()

            await AnthropicModelClient.aclose()
            assert AnthropicModelClient._client_cache.snapshot() == {}

            await model.invoke(messages=[UserMessage(content="hi again")])

        mock_async_client.close.assert_awaited_once()
        replacement.messages.create.assert_awaited_once()
        assert build_mock.call_count == 2


class TestAcloseConnections:
    def _cfg(self, api_base: str) -> ModelClientConfig:
        return ModelClientConfig(
            client_provider=ProviderType.Anthropic,
            api_key="sk-ant",
            api_base=api_base,
            verify_ssl=False,
        )

    @pytest.mark.asyncio
    async def test_aclose_connections_closes_only_given(self):
        cfg_keep = self._cfg("https://api.anthropic.com")
        cfg_drop = self._cfg("https://old.example.com")
        keep_client, drop_client = _mock_async_client(), _mock_async_client()
        AnthropicModelClient._client_cache.get_or_create(
            AnthropicModelClient.connection_key(cfg_keep), lambda: keep_client
        )
        AnthropicModelClient._client_cache.get_or_create(
            AnthropicModelClient.connection_key(cfg_drop), lambda: drop_client
        )

        await AnthropicModelClient.aclose_connections([cfg_drop])

        # Only the targeted connection is closed; the untouched one stays.
        assert drop_client.close.call_count == 1
        assert keep_client.close.call_count == 0
        assert AnthropicModelClient.connection_key(cfg_keep) in AnthropicModelClient._client_cache.snapshot()
        assert AnthropicModelClient.connection_key(cfg_drop) not in AnthropicModelClient._client_cache.snapshot()

    @pytest.mark.asyncio
    async def test_aclose_connections_unknown_config_is_noop(self):
        cfg = self._cfg("https://api.anthropic.com")
        client = _mock_async_client()
        AnthropicModelClient._client_cache.get_or_create(AnthropicModelClient.connection_key(cfg), lambda: client)

        await AnthropicModelClient.aclose_connections([self._cfg("https://other.example.com")])

        assert client.close.call_count == 0
        assert AnthropicModelClient.connection_key(cfg) in AnthropicModelClient._client_cache.snapshot()

    def test_connection_key_includes_auth_mode(self):
        api_key_cfg = self._cfg("https://api.anthropic.com")
        custom_headers_cfg = ModelClientConfig(
            client_provider=ProviderType.Anthropic,
            api_key="sk-ant",
            api_base="https://api.anthropic.com",
            auth_mode=LLMAuthMode.CustomHeaders,
            verify_ssl=False,
        )

        assert (
            AnthropicModelClient.connection_key(api_key_cfg)
            != AnthropicModelClient.connection_key(custom_headers_cfg)
        )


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

        with patch.object(client, "_build_async_anthropic_client", side_effect=fake_build):
            await model.invoke(messages=[UserMessage(content="hi")])
            await model.invoke(messages=[UserMessage(content="hi again")])

        assert len(built) == 2
        assert all(mc.close.call_count == 1 for mc in built)
        assert AnthropicModelClient._client_cache.snapshot() == {}


class TestSdkHttpClientBinding:
    @pytest.mark.asyncio
    async def test_build_uses_sdk_default_async_httpx_client(self):
        from anthropic import DefaultAsyncHttpxClient

        from openjiuwen.core.foundation.llm.model_clients.anthropic_model_client import (
            _anthropic_sdk_httpx_module,
        )

        model = _make_model()
        sdk_client = model._client._build_async_anthropic_client()
        try:
            inner = sdk_client._client
            assert isinstance(inner, DefaultAsyncHttpxClient)
            expected_async_client = _anthropic_sdk_httpx_module().AsyncClient
            assert isinstance(inner, expected_async_client)
            limits = getattr(inner, "_limits", None)
            if limits is not None:
                assert limits.keepalive_expiry == 60.0
        finally:
            await sdk_client.close()


@pytest.mark.asyncio
async def test_shared_anthropic_client_isolated_by_event_loop():
    """The same connection identity reuses AsyncAnthropic clients only within its owner loop."""
    model = _make_model()
    first = model._client._create_async_anthropic_client()
    assert model._client._create_async_anthropic_client() is first

    async def acquire_twice():
        second = model._client._create_async_anthropic_client()
        assert model._client._create_async_anthropic_client() is second
        await AnthropicModelClient.aclose_current_loop()
        assert second.is_closed()
        return second

    second = await asyncio.to_thread(lambda: asyncio.run(acquire_twice()))
    try:
        assert second is not first
        assert not first.is_closed()
    finally:
        await AnthropicModelClient.aclose()


class TestCrossEventLoopPooling:
    def test_sequential_asyncio_run_reuses_within_loop_and_closes_on_exit(self, monkeypatch):
        monkeypatch.setenv("NO_PROXY", "*")
        body = json.dumps(
            {
                "id": "msg_pool",
                "type": "message",
                "role": "assistant",
                "model": "claude-opus-4",
                "content": [{"type": "text", "text": "pong"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 4, "output_tokens": 1},
            }
        ).encode("utf-8")
        requests_seen = []

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                requests_seen.append(1)
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            model = Model(
                model_client_config=ModelClientConfig(
                    client_provider=ProviderType.Anthropic,
                    api_key="sk-ant",
                    api_base=f"http://127.0.0.1:{srv.server_address[1]}",
                    verify_ssl=False,
                    use_shared_llm_http_client=True,
                ),
                model_config=ModelRequestConfig(model="claude-opus-4"),
            )
            orig_build = model._client._build_async_anthropic_client
            builds = []

            def counting_build(timeout=None):
                c = orig_build(timeout=timeout)
                builds.append(c)
                return c

            with patch.object(model._client, "_build_async_anthropic_client", side_effect=counting_build):
                for _ in range(3):

                    async def _two_turns():
                        r1 = await model.invoke(messages=[UserMessage(content="hi")])
                        r2 = await model.invoke(messages=[UserMessage(content="hi2")])
                        return r1.content, r2.content

                    assert asyncio.run(_two_turns()) == ("pong", "pong")
                    assert builds[-1].is_closed()

            assert len(builds) == 3
            assert len(requests_seen) == 6
        finally:
            srv.shutdown()
            srv.server_close()

    def test_manual_loop_closed_without_shutdown_asyncgens_reclaims_loop_and_rebuilds(self):
        model = _make_model(use_shared=True)
        client = model._client
        built = []

        def fake_build(timeout=None):
            mc = _mock_async_client()
            mc.owner_loop = asyncio.get_running_loop()
            built.append(weakref.ref(mc))
            return mc

        with patch.object(client, "_build_async_anthropic_client", side_effect=fake_build):
            loop1 = asyncio.new_event_loop()
            loop1_ref = weakref.ref(loop1)
            try:
                loop1.run_until_complete(model.invoke(messages=[UserMessage(content="hi")]))
            finally:
                loop1.close()
            del loop1
            gc.collect()
            assert loop1_ref() is None
            assert built[0]() is None

            loop2 = asyncio.new_event_loop()
            try:
                loop2.run_until_complete(model.invoke(messages=[UserMessage(content="hi2")]))
                loop2.run_until_complete(AnthropicModelClient.aclose())
            finally:
                loop2.close()

        assert len(built) == 2

