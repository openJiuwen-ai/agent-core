"""原生 SDK 的 IAM GET/POST、重连和鉴权失败边界。"""

import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from openjiuwen.core.foundation.tool import McpServerConfig
from openjiuwen.core.foundation.tool.mcp.client.sse_client import SseClient
from openjiuwen.core.foundation.tool.auth.auth_callback import AuthStrategyRegistry
from openjiuwen.core.runner import Runner


@pytest.fixture
def http_transport(monkeypatch):
    from mcp.client import sse
    original = sse.sse_client
    state = {"requests": [], "closed": 0}

    class Events(httpx.AsyncByteStream):
        def __init__(self):
            self.queue = asyncio.Queue()
        async def __aiter__(self):
            while True:
                yield await self.queue.get()
        async def aclose(self):
            state["closed"] += 1

    def factory(headers=None, timeout=None, auth=None):
        events = Events()
        async def serve(request):
            state["requests"].append(request)
            if request.method == "GET":
                if request.url.path == "/redirect":
                    return httpx.Response(307, headers={"location": "/sse"})
                events.queue.put_nowait(b"event: endpoint\ndata: /messages?sessionId=abc\n\n")
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=events)
            body = json.loads(request.content)
            if "id" in body:
                if body["method"] == "initialize":
                    result = {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}},
                              "serverInfo": {"name": "test", "version": "1"}}
                elif body["method"] == "tools/list":
                    result = {"tools": [{"name": "echo", "inputSchema": {"type": "object"}}]}
                else:
                    result = {"content": [{"type": "text", "text": "ok"}]}
                message = {"jsonrpc": "2.0", "id": body["id"], "result": result}
                events.queue.put_nowait(f"event: message\ndata: {json.dumps(message)}\n\n".encode())
            return httpx.Response(202)
        return httpx.AsyncClient(headers=headers, timeout=timeout, auth=auth,
                                 transport=httpx.MockTransport(serve))

    def transport(*args, **kwargs):
        return original(*args, **{**kwargs, "httpx_client_factory": factory})
    async def dispatch(event, *, auth_config):
        return [await AuthStrategyRegistry.execute_auth(auth_config)]
    monkeypatch.setattr(sse, "sse_client", transport)
    monkeypatch.setattr(Runner.callback_framework, "trigger", AsyncMock(side_effect=dispatch))
    return state


def iam_config(algorithm="SDK-HMAC-SHA256"):
    return McpServerConfig(
        server_name="iam", server_path="https://mcp.myhuaweicloud.com/redirect",
        auth={"kind": "huawei_cloud_iam", "algorithm": algorithm,
              "access_key": "fixture-ak", "secret_key": "fixture-sk", "security_token": "fixture-token",
              "region_id": "cn-north-4", "allowed_domains": ["myhuaweicloud.com"],
              "require_trusted_domain": True},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("algorithm", ["SDK-HMAC-SHA256", "V11-HMAC-SHA256"])
async def test_native_sse_uses_iam_for_discovery_call_redirect_and_reconnect(http_transport, algorithm):
    client = SseClient(iam_config(algorithm))
    async with asyncio.timeout(8):
        try:
            assert await client.connect(timeout=2)
            assert (await client.list_tools())[0].name == "echo"
            assert await client.call_tool("echo", {}) == "ok"
            assert await client.reconnect(timeout=2)
            assert await client.call_tool("echo", {}) == "ok"
        finally:
            assert await client.disconnect(timeout=2)
    assert http_transport["closed"] == 2
    gets = [r for r in http_transport["requests"] if r.method == "GET"]
    assert len(gets) == 4
    assert gets[0].headers["Authorization"] != gets[1].headers["Authorization"]
    assert any(r.method == "POST" for r in http_transport["requests"])
    for request in http_transport["requests"]:
        assert request.headers["Authorization"].startswith(algorithm)
        assert request.headers["X-Security-Token"] == "fixture-token"


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [[], None])
async def test_iam_cannot_fall_back_to_unsigned_request(http_transport, monkeypatch, result):
    monkeypatch.setattr(Runner.callback_framework, "trigger", AsyncMock(return_value=result))
    client = SseClient(iam_config())
    try:
        assert await client.connect(timeout=1) is False
        assert "IAM provider was not created" in str(client._last_connect_error)
    finally:
        await client.disconnect(timeout=1)
    assert http_transport["requests"] == []
