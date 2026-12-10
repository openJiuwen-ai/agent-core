"""原生 SDK 的 IAM GET/POST、重连和鉴权失败边界。"""

import asyncio
import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from openjiuwen.core.foundation.tool import McpServerConfig
from openjiuwen.core.foundation.tool.mcp.client.sse_client import SseClient
from openjiuwen.core.foundation.tool.auth.auth_callback import AuthStrategyRegistry
from openjiuwen.core.foundation.tool.auth import huawei_cloud_iam as iam
from openjiuwen.core.runner import Runner


@pytest.fixture
def http_transport(monkeypatch):
    original = httpx.AsyncClient
    state = {"requests": [], "closed": 0, "redirect_target": "/sse?b=2&a=one%20two", "post_redirect": None}
    monkeypatch.setattr(iam, "datetime", Mock(
        now=Mock(return_value=datetime(2026, 12, 10, tzinfo=timezone.utc))))

    class Events(httpx.AsyncByteStream):
        def __init__(self):
            self.queue = asyncio.Queue()
        async def __aiter__(self):
            while True:
                yield await self.queue.get()
        async def aclose(self):
            state["closed"] += 1

    def factory(*args, **kwargs):
        events = Events()
        async def serve(request):
            state["requests"].append(request)
            if request.method == "GET":
                if request.url.path == "/redirect":
                    return httpx.Response(307, headers={"location": state["redirect_target"]})
                events.queue.put_nowait(b"event: endpoint\ndata: /messages?sessionId=fixture-session\n\n")
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=events)
            if state["post_redirect"] and request.url.path == "/messages":
                return httpx.Response(307, headers={"location": state["post_redirect"]})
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
        return original(*args, **kwargs, transport=httpx.MockTransport(serve))

    async def dispatch(event, *, auth_config):
        return [await AuthStrategyRegistry.execute_auth(auth_config)]
    monkeypatch.setattr(httpx, "AsyncClient", factory)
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
    assert [r.url.path for r in gets] == ["/redirect", "/sse", "/redirect", "/sse"]
    assert gets[0].headers["Authorization"] != gets[1].headers["Authorization"]
    assert any(r.method == "POST" for r in http_transport["requests"])
    for request in http_transport["requests"]:
        assert request.headers["Authorization"].startswith(algorithm)
        assert request.headers["X-Security-Token"] == "fixture-token"
    # Relay 独立实现生成的固定签名向量，与 Provider 单测使用相同的请求。
    signatures = {
        ("SDK-HMAC-SHA256", "GET"): "07d2a75a5168ddec2bb7593845de5c6de0abfcad66d569f0460b947791b3cda4",
        ("SDK-HMAC-SHA256", "POST"): "adbc309af53c1a58dc78c5a378c15ad80a29ff6f0a250d63a1f8e03fa331a9f1",
        ("V11-HMAC-SHA256", "GET"): "71896e5926a51dbf6f4e6003b839669767d8ec95ec031ffe8d0f66ce841c9848",
        ("V11-HMAC-SHA256", "POST"): "df400101306fc1f1b12906fb6697ff6b98bad53c1af3e4833296498cec4dcaff",
    }
    for request in http_transport["requests"]:
        if request.url.path != "/redirect":
            assert request.headers["Authorization"].endswith(signatures[algorithm, request.method])


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [
    "http://mcp.myhuaweicloud.com/sse", "https://evil.test/sse",
])
async def test_unsafe_get_redirect_is_blocked_before_sending(http_transport, caplog, target):
    http_transport["redirect_target"] = target
    client = SseClient(iam_config())
    try:
        assert await client.connect(timeout=2) is False
    finally:
        await client.disconnect(timeout=2)
    assert len(http_transport["requests"]) == 1
    assert http_transport["requests"][0].url.path == "/redirect"
    assert ("HTTPS" if target.startswith("http:") else "trusted domains") in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [
    "http://mcp.myhuaweicloud.com/messages", "https://evil.test/messages",
])
async def test_unsafe_post_redirect_is_blocked_before_sending(http_transport, caplog, target):
    http_transport["post_redirect"] = target
    client = SseClient(iam_config())
    try:
        assert await client.connect(timeout=1) is False
    finally:
        await client.disconnect(timeout=1)
    posts = [r for r in http_transport["requests"] if r.method == "POST"]
    assert len(posts) == 1
    assert all(r.url.scheme == "https" and r.url.host == "mcp.myhuaweicloud.com"
               for r in http_transport["requests"])
    assert ("HTTPS" if target.startswith("http:") else "trusted domains") in caplog.text


@pytest.mark.asyncio
async def test_trusted_cross_host_redirect_is_signed(http_transport):
    http_transport["redirect_target"] = "https://other.myhuaweicloud.com/sse?b=2&a=one%20two"
    client = SseClient(iam_config())
    try:
        assert await client.connect(timeout=2)
        assert (await client.list_tools())[0].name == "echo"
    finally:
        await client.disconnect(timeout=2)
    redirected = http_transport["requests"][1]
    assert redirected.url.host == "other.myhuaweicloud.com"
    assert redirected.headers["Authorization"].endswith(
        "07d2a75a5168ddec2bb7593845de5c6de0abfcad66d569f0460b947791b3cda4")
    assert redirected.headers["X-Security-Token"] == "fixture-token"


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
