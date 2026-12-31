# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tests for the shared HTTP clients behind Responses mode (API key and OpenAI account clients)."""

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import aclosing
from dataclasses import dataclass
from unittest.mock import MagicMock, patch

import httpx
import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.llm import (
    Model,
    ModelClientConfig,
    ModelRequestConfig,
    ProviderType,
    UserMessage,
)
from openjiuwen.core.foundation.llm.model_clients.openai_account_model_client import (
    DEFAULT_OPENAI_ACCOUNT_BASE_URL,
    OpenAIAccountModelClient,
)
from openjiuwen.core.foundation.llm.model_clients.openai_model_client import OpenAIModelClient
from openjiuwen.core.foundation.llm.model_clients.responses_model_client import ResponsesModelClient
from openjiuwen.core.foundation.llm.utils.responses_transport import OpenAIAccountResponsesTransport
from openjiuwen.extensions.external_provider.openai_auth.openai_account_auth import (
    OpenAIAccountAuthManager,
    OpenAIAccountTokens,
)
from tests.unit_tests.fixtures.fake_llm_servers import (  # noqa: F401  (fake_model_server is a fixture)
    fake_model_server,
    reset_model_client_caches,
)

_DELTA = b'event: response.output_text.delta\ndata: {"delta":"ok"}\n\n'
_COMPLETED = (
    b"event: response.completed\n"
    b'data: {"response":{"usage":{"input_tokens":1,"output_tokens":1,"total_tokens":2}}}\n\n'
)


class _TrackedBody(httpx.AsyncByteStream):
    """SSE body that records whether the client closed it."""

    def __init__(self):
        self.closed = False

    async def __aiter__(self):
        yield _DELTA
        yield _DELTA
        yield _COMPLETED

    async def aclose(self) -> None:
        self.closed = True


class _Endpoint:
    """Fake Responses endpoint that also builds the HTTP clients the transports ask for."""

    def __init__(self, set_cookie: str | None = None, statuses: tuple[int, ...] = (), hang: bool = False):
        self.set_cookie = set_cookie
        # Status codes of the first responses, in order; later responses are 200.
        self.statuses = list(statuses)
        # Never answer, so the call waits until it is cancelled.
        self.hang = hang
        self.started = asyncio.Event()
        self.requests: list[httpx.Request] = []
        self.bodies: list[_TrackedBody] = []
        self.clients: list[httpx.AsyncClient] = []
        # Requests a client sent from another event loop than the one it was built
        # on. With real pooled connections these fail ("Event loop is closed").
        self.loop_mismatches = 0

    async def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.hang:
            self.started.set()
            await asyncio.Event().wait()
        if self.statuses:
            return httpx.Response(self.statuses.pop(0), json={"error": {"message": "failed"}})
        body = _TrackedBody()
        self.bodies.append(body)
        headers = {"content-type": "text/event-stream"}
        if self.set_cookie:
            headers["set-cookie"] = self.set_cookie
        return httpx.Response(200, stream=body, headers=headers)

    def make_client(self) -> httpx.AsyncClient:
        built_on = asyncio.get_running_loop()

        async def handle(request: httpx.Request) -> httpx.Response:
            self.loop_mismatches += asyncio.get_running_loop() is not built_on
            return await self.handler(request)

        client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        self.clients.append(client)
        return client

    def serve(self):
        """Patch OpenAIAccountResponsesTransport so every client it builds talks to this endpoint."""
        return patch.object(OpenAIAccountResponsesTransport, "_make_client", self.make_client)

    def serve_real_clients(self):
        """Like serve, but the transports build their clients as in production; only the network is faked."""
        make_client = OpenAIAccountResponsesTransport._make_client

        def make_real_client(transport: OpenAIAccountResponsesTransport) -> httpx.AsyncClient:
            transport._transport = httpx.MockTransport(self.handler)
            client = make_client(transport)
            self.clients.append(client)
            return client

        return patch.object(OpenAIAccountResponsesTransport, "_make_client", make_real_client)

    def read_timeouts(self) -> list[float]:
        return [request.extensions["timeout"]["read"] for request in self.requests]


def _client_config(use_shared: bool = True, api_key: str = "sk-test") -> ModelClientConfig:
    return ModelClientConfig(
        client_provider=ProviderType.OpenAI,
        api_key=api_key,
        api_base="https://api.openai.com/v1",
        verify_ssl=False,
        api_mode="responses",
        use_shared_llm_http_client=use_shared,
    )


def _make_model(use_shared: bool = True, api_key: str = "sk-test") -> Model:
    return Model(
        model_client_config=_client_config(use_shared=use_shared, api_key=api_key),
        model_config=ModelRequestConfig(model="gpt-5.4-mini"),
    )


class _FakeAuthManager:
    token = "access-token"

    def __init__(self, auth_path: str | None = None):
        if auth_path is not None:
            self.auth_path = auth_path

    def resolve_access_token(self, *, force_refresh: bool = False) -> str:
        return self.token


def _account_config(use_shared: bool = True, auth_manager: _FakeAuthManager | None = None) -> ModelClientConfig:
    return ModelClientConfig(
        client_provider=ProviderType.OpenAIAccount,
        api_key="",
        api_base=DEFAULT_OPENAI_ACCOUNT_BASE_URL,
        verify_ssl=False,
        use_shared_llm_http_client=use_shared,
        openai_account_auth_manager=auth_manager or _FakeAuthManager(),
    )


def _make_account_client(
    use_shared: bool = True, auth_manager: _FakeAuthManager | None = None
) -> OpenAIAccountModelClient:
    return OpenAIAccountModelClient(
        ModelRequestConfig(model="gpt-5.4-mini"), _account_config(use_shared, auth_manager)
    )


async def _read_all(stream) -> None:
    async for _ in stream:
        pass


class TestSharedClientPooling:
    @pytest.mark.asyncio
    async def test_shared_client_is_built_once_and_reused_without_hot_path_close(self):
        model = _make_model()
        endpoint = _Endpoint()

        with endpoint.serve():
            await model.invoke(messages=[UserMessage(content="hi")])
            await model.invoke(messages=[UserMessage(content="hi again")])
            await _read_all(model.stream(messages=[UserMessage(content="stream")]))

        # Built once, reused for the next calls.
        assert len(endpoint.clients) == 1
        assert len(endpoint.requests) == 3
        # Never closed on the hot path.
        assert endpoint.clients[0].is_closed is False
        key = OpenAIModelClient.connection_key(model.model_client_config)
        assert OpenAIModelClient._responses_client_cache.snapshot() == {key: endpoint.clients[0]}

    @pytest.mark.asyncio
    async def test_per_request_timeout_applied_without_rebuilding_client(self):
        model = _make_model()
        endpoint = _Endpoint()

        with endpoint.serve():
            await model.invoke(messages=[UserMessage(content="hi")], timeout=12.5)
            await model.invoke(messages=[UserMessage(content="hi")], timeout=30)

        assert len(endpoint.clients) == 1
        assert endpoint.read_timeouts() == [12.5, 30.0]

    @pytest.mark.asyncio
    async def test_different_api_keys_never_share_a_client(self):
        endpoint = _Endpoint()

        with endpoint.serve():
            await _make_model(api_key="sk-tenant-a").invoke(messages=[UserMessage(content="hi")])
            await _make_model(api_key="sk-tenant-b").invoke(messages=[UserMessage(content="hi")])

        assert len(endpoint.clients) == 2
        assert len(OpenAIModelClient._responses_client_cache.snapshot()) == 2

    @pytest.mark.asyncio
    async def test_stream_closed_early_closes_response_but_keeps_shared_client(self):
        model = _make_model()
        endpoint = _Endpoint()

        with endpoint.serve():
            async with aclosing(model.stream(messages=[UserMessage(content="hi")])) as chunks:
                async for _ in chunks:
                    break
            # Closed at once, not when the abandoned stream is garbage collected.
            assert endpoint.bodies[0].closed is True
            assert endpoint.clients[0].is_closed is False

            await model.invoke(messages=[UserMessage(content="hi again")])

        assert len(endpoint.clients) == 1

    def test_built_client_keeps_idle_connections_for_60_seconds(self):
        with patch(
            "openjiuwen.core.foundation.llm.utils.responses_transport.httpx.AsyncHTTPTransport",
            return_value=MagicMock(),
        ) as http_transport_cls:
            OpenAIAccountResponsesTransport()._make_client()

        assert http_transport_cls.call_args.kwargs["limits"].keepalive_expiry == 60.0

    @pytest.mark.asyncio
    async def test_aclose_closes_cached_clients_and_clears_cache(self):
        model = _make_model()
        endpoint = _Endpoint()

        with endpoint.serve():
            await model.invoke(messages=[UserMessage(content="hi")])

        assert OpenAIModelClient._responses_client_cache.snapshot()

        await OpenAIModelClient.aclose()

        assert endpoint.clients[0].is_closed is True
        assert OpenAIModelClient._responses_client_cache.snapshot() == {}


class TestEventLoops:
    def test_each_asyncio_run_gets_its_own_shared_client(self):
        model = _make_model()
        endpoint = _Endpoint()

        with endpoint.serve():
            for _ in range(3):
                asyncio.run(model.invoke(messages=[UserMessage(content="hi")]))

        # A client from a loop that is gone is never reused.
        assert len(endpoint.clients) == 3
        assert endpoint.loop_mismatches == 0

    def test_threads_running_their_own_loops_each_get_a_client(self):
        model = _make_model()
        endpoint = _Endpoint()
        both_loops_running = threading.Barrier(2, timeout=10)

        async def call_twice():
            await model.invoke(messages=[UserMessage(content="hi")])
            await asyncio.to_thread(both_loops_running.wait)
            await model.invoke(messages=[UserMessage(content="hi again")])

        with endpoint.serve(), ThreadPoolExecutor(max_workers=2) as pool:
            for future in [pool.submit(asyncio.run, call_twice()) for _ in range(2)]:
                future.result(timeout=30)

        # Each loop reuses its own client for its second call.
        assert len(endpoint.clients) == 2
        assert len(endpoint.requests) == 4
        assert endpoint.loop_mismatches == 0

    def test_aclose_closes_another_running_loops_client_on_that_loop(self):
        model = _make_model()
        endpoint = _Endpoint()
        other_loop = asyncio.new_event_loop()
        thread = threading.Thread(target=other_loop.run_forever)
        thread.start()

        try:
            with endpoint.serve():
                call = model.invoke(messages=[UserMessage(content="hi")])
                asyncio.run_coroutine_threadsafe(call, other_loop).result(timeout=10)
            # Closed from this thread's loop, as on a config reload.
            asyncio.run(OpenAIModelClient.aclose_connections([model.model_client_config]))
            # The close runs on the loop that owns the client's connections before returning.
            assert endpoint.clients[0].is_closed is True
        finally:
            other_loop.call_soon_threadsafe(other_loop.stop)
            thread.join(timeout=10)
            other_loop.close()

    def test_aclose_only_forgets_a_closed_loops_client(self):
        model = _make_model()
        endpoint = _Endpoint()

        loop = asyncio.new_event_loop()
        try:
            with endpoint.serve():
                loop.run_until_complete(model.invoke(messages=[UserMessage(content="hi")]))
        finally:
            loop.close()

        # That loop closed without draining async generators and can't run a close,
        # so aclose() only drops the stale entry instead of awaiting on a foreign loop.
        assert asyncio.run(OpenAIModelClient._responses_client_cache.aclose()) == 0
        assert endpoint.clients[0].is_closed is False


class TestAcloseConnections:
    @pytest.mark.asyncio
    async def test_aclose_connections_closes_only_given(self):
        model_keep = _make_model(api_key="sk-keep")
        model_drop = _make_model(api_key="sk-drop")
        endpoint = _Endpoint()

        with endpoint.serve():
            await model_keep.invoke(messages=[UserMessage(content="hi")])
            await model_drop.invoke(messages=[UserMessage(content="hi")])

        await OpenAIModelClient.aclose_connections([model_drop.model_client_config])

        # Only the targeted connection is closed; the untouched one stays.
        keep_client, drop_client = endpoint.clients
        assert drop_client.is_closed is True
        assert keep_client.is_closed is False
        assert OpenAIModelClient._responses_client_cache.snapshot() == {
            OpenAIModelClient.connection_key(model_keep.model_client_config): keep_client
        }

    @pytest.mark.asyncio
    async def test_responses_model_client_closes_the_cache_both_clients_share(self):
        assert OpenAIModelClient._responses_client_cache is ResponsesModelClient._responses_client_cache
        # Model builds a ResponsesModelClient; the directly built client hands its call off.
        model_keep = _make_model(api_key="sk-keep")
        direct_drop = OpenAIModelClient(ModelRequestConfig(model="gpt-5.4-mini"), _client_config(api_key="sk-drop"))
        endpoint = _Endpoint()

        with endpoint.serve():
            await model_keep.invoke(messages=[UserMessage(content="hi")])
            await direct_drop.invoke(messages=[UserMessage(content="hi")])

        await ResponsesModelClient.aclose_connections([direct_drop.model_client_config])

        keep_client, drop_client = endpoint.clients
        assert (drop_client.is_closed, keep_client.is_closed) == (True, False)

        await OpenAIModelClient.aclose()

        assert keep_client.is_closed is True
        assert ResponsesModelClient._responses_client_cache.snapshot() == {}


class TestFallbackClient:
    @pytest.mark.asyncio
    async def test_fallback_builds_and_closes_client_per_call(self):
        model = _make_model(use_shared=False)
        endpoint = _Endpoint()

        with endpoint.serve():
            await model.invoke(messages=[UserMessage(content="hi")])
            await _read_all(model.stream(messages=[UserMessage(content="hi again")]))

        # A fresh client per call, each closed after use.
        assert len(endpoint.clients) == 2
        assert all(client.is_closed for client in endpoint.clients)
        # Shared cache stays empty in fallback mode.
        assert OpenAIModelClient._responses_client_cache.snapshot() == {}

    @pytest.mark.asyncio
    async def test_request_is_the_same_with_and_without_shared_client(self):
        endpoint = _Endpoint()

        with endpoint.serve():
            await _make_model(use_shared=True).invoke(messages=[UserMessage(content="hi")], timeout=12.5)
            await _make_model(use_shared=False).invoke(messages=[UserMessage(content="hi")], timeout=12.5)

        shared, fallback = endpoint.requests
        assert shared.url == fallback.url
        assert shared.content == fallback.content
        assert dict(shared.headers) == dict(fallback.headers)
        assert endpoint.read_timeouts() == [12.5, 12.5]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("outcome", ["error", "cancel"])
    @pytest.mark.parametrize("login", [False, True], ids=["api_key", "chatgpt_login"])
    async def test_per_call_client_closed_when_call_fails_or_is_cancelled(self, login, outcome):
        endpoint = _Endpoint(statuses=(500,), hang=outcome == "cancel")
        if login:
            call = _make_account_client(use_shared=False).invoke("hi")
        else:
            call = _make_model(use_shared=False).invoke(messages=[UserMessage(content="hi")])

        with endpoint.serve():
            task = asyncio.create_task(call)
            if outcome == "cancel":
                await endpoint.started.wait()
                task.cancel()
            with pytest.raises(asyncio.CancelledError if outcome == "cancel" else BaseError):
                await task

        assert len(endpoint.clients) == 1
        assert endpoint.clients[0].is_closed is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stream", [False, True], ids=["invoke", "stream"])
    @pytest.mark.parametrize("login", [False, True], ids=["api_key", "chatgpt_login"])
    async def test_failing_close_of_the_per_call_client_keeps_the_call_error(self, login, stream):
        endpoint = _Endpoint(statuses=(500,))

        def make_client_whose_close_fails(transport: OpenAIAccountResponsesTransport) -> httpx.AsyncClient:
            client = endpoint.make_client()

            async def fail_to_close() -> None:
                raise RuntimeError("close failed")

            client.aclose = fail_to_close
            return client

        if login:
            client = _make_account_client(use_shared=False)
            call = _read_all(client.stream("hi")) if stream else client.invoke("hi")
        else:
            model = _make_model(use_shared=False)
            messages = [UserMessage(content="hi")]
            call = _read_all(model.stream(messages=messages)) if stream else model.invoke(messages=messages)

        with patch.object(OpenAIAccountResponsesTransport, "_make_client", make_client_whose_close_fails):
            with pytest.raises(BaseError) as caught:
                await call

        # The close failure is only logged; the caller still gets the failed call.
        assert "500" in str(caught.value)


class TestOpenAIAccountClientPooling:
    @pytest.mark.asyncio
    async def test_one_shared_client_serves_calls_with_any_timeout(self):
        client = _make_account_client()
        endpoint = _Endpoint()

        with endpoint.serve():
            await client.invoke("hi")
            # A timeout other than the config's used to build a new client that was never closed.
            await client.invoke("hi", timeout=7.5)
            await _read_all(client.stream("hi", timeout=7.5))

        assert len(endpoint.clients) == 1
        assert endpoint.clients[0].is_closed is False
        assert endpoint.read_timeouts() == [client.model_client_config.timeout, 7.5, 7.5]
        key = OpenAIAccountModelClient.connection_key(client.model_client_config)
        assert OpenAIAccountModelClient._responses_client_cache.snapshot() == {key: endpoint.clients[0]}

    @pytest.mark.asyncio
    async def test_stream_closed_early_closes_response_but_keeps_shared_client(self):
        client = _make_account_client()
        endpoint = _Endpoint()

        with endpoint.serve():
            async with aclosing(client.stream("hi")) as chunks:
                async for _ in chunks:
                    break

        assert endpoint.bodies[0].closed is True
        assert endpoint.clients[0].is_closed is False

    @pytest.mark.asyncio
    async def test_aclose_and_aclose_connections_close_cached_clients(self):
        client = _make_account_client()
        other_config = _account_config().model_copy(update={"api_base": "https://other.example/backend-api"})
        other = OpenAIAccountModelClient(ModelRequestConfig(model="gpt-5.4-mini"), other_config)
        endpoint = _Endpoint()

        with endpoint.serve():
            await client.invoke("hi")
            await other.invoke("hi")

        await OpenAIAccountModelClient.aclose_connections([other_config])

        assert [c.is_closed for c in endpoint.clients] == [False, True]
        assert list(OpenAIAccountModelClient._responses_client_cache.snapshot()) == [
            OpenAIAccountModelClient.connection_key(client.model_client_config)
        ]

        await OpenAIAccountModelClient.aclose()

        assert all(c.is_closed for c in endpoint.clients)
        assert OpenAIAccountModelClient._responses_client_cache.snapshot() == {}

    @pytest.mark.asyncio
    async def test_fallback_builds_and_closes_client_per_call(self):
        client = _make_account_client(use_shared=False)
        endpoint = _Endpoint()

        with endpoint.serve():
            await client.invoke("hi")
            await _read_all(client.stream("hi"))

        assert len(endpoint.clients) == 2
        assert all(c.is_closed for c in endpoint.clients)
        assert OpenAIAccountModelClient._responses_client_cache.snapshot() == {}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stream", [False, True], ids=["invoke", "stream"])
    @pytest.mark.parametrize("use_shared", [True, False], ids=["shared", "per_call"])
    async def test_auth_retry_reuses_the_call_client_and_releases_it(self, use_shared, stream):
        client = _make_account_client(use_shared=use_shared)
        endpoint = _Endpoint(statuses=(401,))

        with endpoint.serve():
            if stream:
                await _read_all(client.stream("hi"))
            else:
                await client.invoke("hi")

        # The retry after the 401 goes out on the same client; afterwards only
        # a per-call client is closed.
        assert len(endpoint.requests) == 2
        assert len(endpoint.clients) == 1
        assert endpoint.clients[0].is_closed is not use_shared

    @pytest.mark.asyncio
    async def test_accounts_never_share_a_client_and_no_client_sends_a_cookie(self):
        # The backend sets a cookie; a client that kept it would send it with the next call.
        endpoint = _Endpoint(set_cookie="session=first-account")
        first = _make_account_client(auth_manager=_FakeAuthManager(auth_path="first.json"))
        second = _make_account_client(auth_manager=_FakeAuthManager(auth_path="second.json"))
        no_store = _make_account_client(auth_manager=_FakeAuthManager())
        first_again = _make_account_client(auth_manager=_FakeAuthManager(auth_path="first.json"))

        with endpoint.serve_real_clients():
            for client in (first, second, no_store, first_again):
                await client.invoke("hi")

        # One client per account; the same token store is the same account.
        assert len(endpoint.clients) == 3
        cookies = [request.headers.get("cookie") for request in endpoint.requests]
        assert cookies == [None, None, None, None]

    @pytest.mark.asyncio
    async def test_no_cookie_goes_out_after_another_account_logs_in_to_the_same_store(self):
        endpoint = _Endpoint(set_cookie="session=first-account")
        manager = _FakeAuthManager(auth_path="store.json")
        client = _make_account_client(auth_manager=manager)

        with endpoint.serve_real_clients():
            await client.invoke("hi")
            manager.token = "second-account-token"  # another account logs in to the same store
            await client.invoke("hi")

        # The same shared client serves both accounts, and sends no cookie of the first.
        assert len(endpoint.clients) == 1
        tokens = [request.headers["authorization"] for request in endpoint.requests]
        assert tokens == ["Bearer access-token", "Bearer second-account-token"]
        assert [request.headers.get("cookie") for request in endpoint.requests] == [None, None]

    def test_connection_key_cleans_the_address_and_the_store_path(self, tmp_path):
        config = _account_config(auth_manager=_FakeAuthManager(auth_path=str(tmp_path / "store" / "auth.json")))
        messy = _account_config(auth_manager=_FakeAuthManager(auth_path=f"{tmp_path}/store/../store/auth.json"))
        messy = messy.model_copy(update={"api_base": f" {DEFAULT_OPENAI_ACCOUNT_BASE_URL}/chat/completions/ "})

        assert OpenAIAccountModelClient.connection_key(messy) == OpenAIAccountModelClient.connection_key(config)

    @pytest.mark.asyncio
    async def test_client_without_a_manager_stays_keyed_by_its_own_store(self, monkeypatch, tmp_path):
        store = tmp_path / "first.json"
        tokens = OpenAIAccountTokens(
            access_token="access-token", refresh_token="refresh", expires_at=time.time() + 3600
        )
        OpenAIAccountAuthManager(auth_path=store).save_tokens(tokens)
        monkeypatch.setenv("OPENJIUWEN_AUTH_FILE", str(store))
        config = _account_config().model_copy(update={"openai_account_auth_manager": None})
        client = OpenAIAccountModelClient(ModelRequestConfig(model="gpt-5.4-mini"), config)
        # The variable changes after the client built its own manager on the first store.
        monkeypatch.setenv("OPENJIUWEN_AUTH_FILE", str(tmp_path / "second.json"))
        endpoint = _Endpoint()

        with endpoint.serve():
            await client.invoke("hi")

        first_store = _account_config(auth_manager=_FakeAuthManager(auth_path=str(store)))
        assert list(OpenAIAccountModelClient._responses_client_cache.snapshot()) == [
            OpenAIAccountModelClient.connection_key(first_store)
        ]

    @pytest.mark.asyncio
    async def test_clients_without_a_manager_share_the_client_their_config_names(self, monkeypatch, tmp_path):
        store = tmp_path / "auth.json"
        tokens = OpenAIAccountTokens(
            access_token="access-token", refresh_token="refresh", expires_at=time.time() + 3600
        )
        OpenAIAccountAuthManager(auth_path=store).save_tokens(tokens)
        monkeypatch.setenv("OPENJIUWEN_AUTH_FILE", str(store))
        config = _account_config().model_copy(update={"openai_account_auth_manager": None})
        clients = [OpenAIAccountModelClient(ModelRequestConfig(model="gpt-5.4-mini"), config) for _ in range(2)]
        endpoint = _Endpoint()

        with endpoint.serve():
            for client in clients:
                await client.invoke("hi")
        await OpenAIAccountModelClient.aclose_connections([config])

        # The manager each client builds uses the default store, which connection_key(config) names too.
        assert len(endpoint.clients) == 1
        assert endpoint.clients[0].is_closed

    @pytest.mark.asyncio
    async def test_aclose_connections_finds_a_default_store_client_after_the_store_moved(
        self, monkeypatch, tmp_path
    ):
        first = tmp_path / "first.json"
        tokens = OpenAIAccountTokens(
            access_token="access-token", refresh_token="refresh", expires_at=time.time() + 3600
        )
        OpenAIAccountAuthManager(auth_path=first).save_tokens(tokens)
        monkeypatch.setenv("OPENJIUWEN_AUTH_FILE", str(first))
        config = _account_config().model_copy(update={"openai_account_auth_manager": None})
        default_store = OpenAIAccountModelClient(ModelRequestConfig(model="gpt-5.4-mini"), config)
        other_store = _make_account_client(auth_manager=_FakeAuthManager(auth_path=str(tmp_path / "other.json")))
        endpoint = _Endpoint()

        with endpoint.serve():
            await default_store.invoke("hi")
            await other_store.invoke("hi")
        # The default store moves, so connection_key(config) now names another file.
        monkeypatch.setenv("OPENJIUWEN_AUTH_FILE", str(tmp_path / "second.json"))
        await OpenAIAccountModelClient.aclose_connections([config])

        # The client built while the default store was the first file is closed;
        # a client with its own manager on another store is not.
        assert [c.is_closed for c in endpoint.clients] == [True, False]

    @pytest.mark.asyncio
    async def test_auth_manager_without_store_path_is_keyed_by_identity(self):
        @dataclass
        class _DataclassAuthManager:  # eq=True leaves it unhashable
            token: str = "access-token"

            def resolve_access_token(self, *, force_refresh: bool = False) -> str:
                return self.token

        manager = _DataclassAuthManager()
        endpoint = _Endpoint()

        with endpoint.serve():
            await _make_account_client(auth_manager=manager).invoke("hi")
            await _make_account_client(auth_manager=manager).invoke("hi")
            await _make_account_client(auth_manager=_DataclassAuthManager()).invoke("hi")

        # The same manager shares a client; an equal but different manager doesn't.
        assert len(endpoint.clients) == 2


class TestFakeServerReset:
    @pytest.mark.asyncio
    async def test_reset_model_client_caches_closes_both_responses_caches(self, fake_model_server):  # noqa: F811
        # Each client is built with the fake server's transport, so a client left
        # cached would send a later test's requests to this test's server.
        await _make_model().invoke(messages=[UserMessage(content="hi")])
        await _make_account_client().invoke("hi")
        clients = [
            *OpenAIModelClient._responses_client_cache.snapshot().values(),
            *OpenAIAccountModelClient._responses_client_cache.snapshot().values(),
        ]
        assert len(clients) == 2
        assert len(fake_model_server.requests) == 2

        await reset_model_client_caches()

        assert all(c.is_closed for c in clients)
        assert OpenAIModelClient._responses_client_cache.snapshot() == {}
        assert OpenAIAccountModelClient._responses_client_cache.snapshot() == {}
