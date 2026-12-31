# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Verify shared SDK client ownership through model calls and administrative close."""

import asyncio
import gc
import http.server
import json
import threading
import weakref
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import MagicMock

import pytest

from openjiuwen.core.foundation.llm import Model, ModelClientConfig, ModelRequestConfig, ProviderType, UserMessage
from openjiuwen.core.foundation.llm.model_clients.anthropic_model_client import AnthropicModelClient
from openjiuwen.core.foundation.llm.model_clients.openai_model_client import OpenAIModelClient
from tests.unit_tests.core.foundation.llm import test_anthropic_client_pooling, test_openai_client_pooling


@dataclass(frozen=True)
class _Provider:
    kind: ProviderType
    model: str
    builder: str
    response: dict
    path: str = ""

    def make_model(self, url: str, *, api_key: str = "test-key") -> Model:
        return Model(
            model_client_config=ModelClientConfig(
                client_provider=self.kind,
                api_key=api_key,
                api_base=url + self.path,
                verify_ssl=False,
                use_shared_llm_http_client=True,
            ),
            model_config=ModelRequestConfig(model=self.model),
        )


_OPENAI = _Provider(
    ProviderType.OpenAI,
    "gpt-4o-mini",
    "_build_async_openai_client",
    {
        "id": "chatcmpl-loop",
        "object": "chat.completion",
        "created": 1,
        "model": "gpt-4o-mini",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "pong"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 4, "completion_tokens": 1, "total_tokens": 5},
    },
    path="/v1",
)
_ANTHROPIC = _Provider(
    ProviderType.Anthropic,
    "claude-opus-4",
    "_build_async_anthropic_client",
    {
        "id": "msg_loop",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-4",
        "content": [{"type": "text", "text": "pong"}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 4, "output_tokens": 1},
    },
)
_FAKE_CLIENTS = {
    ProviderType.OpenAI: test_openai_client_pooling._mock_async_client,
    ProviderType.Anthropic: test_anthropic_client_pooling._mock_async_client,
}


@pytest.fixture(autouse=True)
def _reset_shared_client_pools():
    OpenAIModelClient._client_cache.clear()
    AnthropicModelClient._client_cache.clear()
    yield
    OpenAIModelClient._client_cache.clear()
    AnthropicModelClient._client_cache.clear()


@pytest.fixture(params=[_OPENAI, _ANTHROPIC], ids=["openai", "anthropic"])
def provider(request):
    return request.param


@pytest.fixture
def endpoint(provider, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("no_proxy", "*")
    response = json.dumps(provider.response).encode()
    ports = []

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            ports.append(self.client_address[1])
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", ports
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


def _run_on(loop, coroutine):
    return asyncio.run_coroutine_threadsafe(coroutine, loop).result(timeout=10)


@contextmanager
def _running_loop():
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    try:
        yield loop
    finally:
        try:
            _run_on(loop, loop.shutdown_asyncgens())
        finally:
            loop.call_soon_threadsafe(loop.stop)
            thread.join(timeout=10)
            assert not thread.is_alive()
            loop.close()


@dataclass
class _BuiltClient:
    sdk: Any
    owner: asyncio.AbstractEventLoop
    close_loops: list[asyncio.AbstractEventLoop] = field(default_factory=list)


def _track_clients(model, provider, monkeypatch):
    clients = []
    build = getattr(model._client, provider.builder)

    def tracked_build(*args, **kwargs):
        sdk = build(*args, **kwargs)
        tracked = _BuiltClient(sdk, asyncio.get_running_loop())
        clients.append(tracked)
        close = sdk.close

        async def owner_only_close():
            loop = asyncio.get_running_loop()
            tracked.close_loops.append(loop)
            assert loop is tracked.owner
            await close()

        sdk.close = owner_only_close
        return sdk

    monkeypatch.setattr(model._client, provider.builder, tracked_build)
    return clients


async def _ask(model):
    response = await model.invoke(messages=[UserMessage(content="ping")])
    return response.content


def _close_remaining(clients):
    for tracked in clients:
        if not tracked.sdk.is_closed():
            _run_on(tracked.owner, tracked.sdk.close())


def test_active_event_loops_each_reuse_and_close_their_own_pool(provider, endpoint, monkeypatch):
    url, ports = endpoint
    model = provider.make_model(url)
    clients = _track_clients(model, provider, monkeypatch)

    with _running_loop() as loop_a, _running_loop() as loop_b:
        try:
            for loop in (loop_a, loop_b, loop_a, loop_b):
                assert _run_on(loop, _ask(model)) == "pong"

            assert [client.owner for client in clients] == [loop_a, loop_b]
            client_a, client_b = clients
            assert (ports[0], ports[1]) == (ports[2], ports[3])
            assert ports[0] != ports[1]

            _run_on(loop_a, loop_a.shutdown_asyncgens())
            assert client_a.close_loops == [loop_a] and client_a.sdk.is_closed()
            assert client_b.close_loops == [] and not client_b.sdk.is_closed()
            assert _run_on(loop_b, _ask(model)) == "pong"
            assert len(clients) == 2 and ports[4] == ports[1]

            _run_on(loop_b, loop_b.shutdown_asyncgens())
            assert client_b.close_loops == [loop_b] and client_b.sdk.is_closed()
        finally:
            _close_remaining(clients)

    assert client_a.close_loops == [loop_a]
    assert client_b.close_loops == [loop_b]


@pytest.mark.parametrize("graceful", [False, True], ids=["direct-close", "shutdown-asyncgens"])
def test_loop_close_allows_gc_and_next_model_call(provider, monkeypatch, graceful):
    model = provider.make_model("https://direct-loop-close.example.test")
    built = []
    closed = []

    def fake_build(*args, **kwargs):
        sdk = _FAKE_CLIENTS[provider.kind]()
        # A pooled transport can retain its event loop. Attribute that reference
        # to the client without the test keeping either object alive itself.
        sdk.owner_loop = asyncio.get_running_loop()
        instance = len(built)
        built.append(weakref.ref(sdk))

        async def close():
            closed.append(instance)

        sdk.close.side_effect = close
        return sdk

    monkeypatch.setattr(model._client, provider.builder, fake_build)
    loop = asyncio.new_event_loop()
    loop_ref = weakref.ref(loop)
    try:
        assert loop.run_until_complete(_ask(model)) == "ok"
        if graceful:
            loop.run_until_complete(loop.shutdown_asyncgens())
    finally:
        loop.close()
    del loop
    gc.collect()
    loop_reclaimed = loop_ref() is None
    sdk_reclaimed = built[0]() is None

    assert asyncio.run(_ask(model)) == "ok"
    assert len(built) == 2
    assert closed == ([0, 1] if graceful else [1])
    assert loop_reclaimed, "the closed loop is still retained"
    assert sdk_reclaimed, "the closed loop's SDK client is still retained"


@pytest.mark.parametrize("targeted", [True, False], ids=["targeted", "all"])
def test_admin_close_runs_on_each_live_owner_loop(provider, endpoint, monkeypatch, targeted):
    url, _ = endpoint
    model = provider.make_model(url)
    other = provider.make_model(url, api_key="other-test-key")
    clients = _track_clients(model, provider, monkeypatch)
    other_clients = _track_clients(other, provider, monkeypatch)
    client_type = type(model._client)

    with _running_loop() as loop_a, _running_loop() as loop_b:
        try:
            for loop in (loop_a, loop_b):
                assert _run_on(loop, _ask(model)) == "pong"
            assert _run_on(loop_b, _ask(other)) == "pong"
            client_a, client_b = clients
            (other_client,) = other_clients

            if targeted:
                asyncio.run(client_type.aclose_connections([model._client.model_client_config]))
            else:
                asyncio.run(client_type.aclose())

            assert client_a.close_loops == [loop_a] and client_a.sdk.is_closed()
            assert client_b.close_loops == [loop_b] and client_b.sdk.is_closed()
            if targeted:
                assert other_client.close_loops == [] and not other_client.sdk.is_closed()
                assert _run_on(loop_b, _ask(other)) == "pong"
                assert len(other_clients) == 1
                asyncio.run(client_type.aclose())
            assert other_client.close_loops == [loop_b] and other_client.sdk.is_closed()
        finally:
            _close_remaining([*clients, *other_clients])

    assert client_a.close_loops == [loop_a]
    assert client_b.close_loops == [loop_b]
    assert other_client.close_loops == [loop_b]


def test_admin_close_of_paused_owner_completes_when_owner_resumes(provider, monkeypatch):
    model = provider.make_model("https://paused-loop.example.test")
    client_type = type(model._client)
    client = _FAKE_CLIENTS[provider.kind]()
    close_loops = []
    closed = asyncio.Event()

    async def close():
        close_loops.append(asyncio.get_running_loop())
        assert close_loops[-1] is owner
        closed.set()

    client.close.side_effect = close
    monkeypatch.setattr(model._client, provider.builder, MagicMock(return_value=client))

    async def wait_for_close():
        await asyncio.wait_for(closed.wait(), timeout=2)

    owner = asyncio.new_event_loop()
    try:
        assert owner.run_until_complete(_ask(model)) == "ok"
        assert not owner.is_running()
        config = model._client.model_client_config
        asyncio.run(asyncio.wait_for(client_type.aclose_connections([config]), timeout=2))
        client.close.assert_not_awaited()
        owner.run_until_complete(wait_for_close())
        assert close_loops == [owner]
    finally:
        owner.run_until_complete(owner.shutdown_asyncgens())
        owner.close()

    client.close.assert_awaited_once()


@pytest.mark.parametrize("claim", [False, True], ids=["unbound", "claimed"])
def test_sync_acquire_reuses_client_and_keeps_explicit_close_working(provider, monkeypatch, claim):
    model = provider.make_model("https://sync-acquire.example.test")
    client_type = type(model._client)
    client = _FAKE_CLIENTS[provider.kind]()
    build = MagicMock(return_value=client)
    monkeypatch.setattr(model._client, provider.builder, build)
    acquire = getattr(model._client, provider.builder.replace("_build_", "_create_", 1))
    close_loops = []

    async def close():
        close_loops.append(asyncio.get_running_loop())

    async def admin_close():
        await client_type.aclose()
        return asyncio.get_running_loop()

    client.close.side_effect = close
    assert acquire() is client
    assert acquire() is client
    build.assert_called_once()

    if claim:
        with _running_loop() as owner:
            assert _run_on(owner, _ask(model)) == "ok"
            build.assert_called_once()
            asyncio.run(admin_close())
            assert close_loops == [owner]
    else:
        caller = asyncio.run(admin_close())
        assert close_loops == [caller]

    client.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_close_tasks_for_loop_and_aclose_current_loop_symmetry(provider, monkeypatch):
    """Both OpenAI and Anthropic clients expose symmetric loop-drain hooks for persistent hosts."""
    model = provider.make_model("https://host-drain.example.test")
    client_type = type(model._client)
    client = _FAKE_CLIENTS[provider.kind]()
    started = asyncio.Event()
    release = asyncio.Event()

    async def blocked_close():
        started.set()
        await release.wait()

    client.close.side_effect = blocked_close
    monkeypatch.setattr(model._client, provider.builder, MagicMock(return_value=client))

    assert await _ask(model) == "ok"
    loop = asyncio.get_running_loop()
    evict_task = asyncio.create_task(client_type.aclose_current_loop())
    await asyncio.wait_for(started.wait(), timeout=2)

    close_tasks = client_type.close_tasks_for_loop(loop)
    assert len(close_tasks) == 1
    (close_task,) = close_tasks
    assert not close_task.done()

    release.set()
    await evict_task
    assert client_type.close_tasks_for_loop(loop) == set()
    client.close.assert_awaited_once()
