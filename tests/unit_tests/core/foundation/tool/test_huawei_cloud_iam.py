"""IAM 配置与实际 HTTP 签名回归，凭据均为占位值。"""

from datetime import datetime, timezone

import httpx
import pytest
from mcp.shared._httpx_utils import request_within_origin

from openjiuwen.core.foundation.tool import McpServerConfig
from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.tool.auth import huawei_cloud_iam as iam
from openjiuwen.core.foundation.tool.auth.huawei_cloud_iam import HuaweiCloudIamAuthConfig, HuaweiCloudIamProvider
from openjiuwen.core.foundation.tool.mcp.client.sse_client import SseClient


def iam_descriptor():
    return {
        "kind": "huawei_cloud_iam", "algorithm": "SDK-HMAC-SHA256",
        "access_key": "fixture-ak", "secret_key": "fixture-sk",
        "security_token": "fixture-token", "project_id": "fixture-project",
        "allowed_domains": ["myhuaweicloud.com"], "require_trusted_domain": True,
    }


def test_descriptor_survives_sdk_model_roundtrip():
    config = McpServerConfig(server_name="iam", server_path="https://mcp.myhuaweicloud.com/sse",
                             auth=iam_descriptor())
    assert config.model_dump(exclude_none=True)["auth"] == iam_descriptor()
    assert McpServerConfig(**config.model_dump()).auth is not None


# 预期由 Relay 的独立 TypeScript 签名实现生成，测试运行不依赖 Relay 仓库。
SIGNATURES = {
    ("SDK-HMAC-SHA256", "GET"): "07d2a75a5168ddec2bb7593845de5c6de0abfcad66d569f0460b947791b3cda4",
    ("SDK-HMAC-SHA256", "POST"): "adbc309af53c1a58dc78c5a378c15ad80a29ff6f0a250d63a1f8e03fa331a9f1",
    ("V11-HMAC-SHA256", "GET"): "71896e5926a51dbf6f4e6003b839669767d8ec95ec031ffe8d0f66ce841c9848",
    ("V11-HMAC-SHA256", "POST"): "df400101306fc1f1b12906fb6697ff6b98bad53c1af3e4833296498cec4dcaff",
}


@pytest.fixture
def fixed_date(monkeypatch):
    class FixedDate(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 10, tzinfo=timezone.utc)
    monkeypatch.setattr(iam, "datetime", FixedDate)


@pytest.mark.asyncio
@pytest.mark.parametrize("algorithm", ["SDK-HMAC-SHA256", "V11-HMAC-SHA256"])
async def test_actual_http_requests_match_relay_vectors(algorithm, fixed_date):
    descriptor = {**iam_descriptor(), "algorithm": algorithm, "region_id": "cn-north-4"}
    provider = HuaweiCloudIamProvider(HuaweiCloudIamAuthConfig(**descriptor),
                                      {"Authorization": "stale", "X-User": "keep"}, {})
    sent = []
    def capture(request):
        sent.append(request)
        return httpx.Response(200)
    async with httpx.AsyncClient(auth=provider, transport=httpx.MockTransport(capture)) as client:
        await client.get("https://mcp.cn-north-4.myhuaweicloud.com/sse?b=2&a=one%20two")
        await client.post("https://mcp.cn-north-4.myhuaweicloud.com/messages?sessionId=fixture-session",
                          json={"method": "tools/call"})
    for request in sent:
        assert request.headers["Authorization"].endswith(SIGNATURES[algorithm, request.method])
        assert request.headers["X-Security-Token"] == "fixture-token"
        assert request.headers["X-Project-ID"] == "fixture-project"
        assert request.headers["X-User"] == "keep"
        assert request.headers["X-Sdk-Content-Sha256"] == "UNSIGNED-PAYLOAD"
        assert "fixture-sk" not in str(request.headers)


@pytest.mark.asyncio
@pytest.mark.parametrize("algorithm", ["SDK-HMAC-SHA256", "V11-HMAC-SHA256"])
@pytest.mark.parametrize("method, status, location", [
    ("GET", 307, "/sse?b=2&a=one%20two"),
    ("POST", 307, "/messages?sessionId=fixture-session"),
    ("POST", 303, "/sse?b=2&a=one%20two"),
])
async def test_sdk_redirect_policy_and_signatures(algorithm, method, status, location, fixed_date, monkeypatch):
    descriptor = {**iam_descriptor(), "algorithm": algorithm, "region_id": "cn-north-4"}
    provider = HuaweiCloudIamProvider(HuaweiCloudIamAuthConfig(**descriptor), {}, {})
    sent = []

    def capture(request):
        sent.append(request)
        if len(sent) == 1:
            return httpx.Response(status, headers={"location": location})
        return httpx.Response(200)

    original = httpx.AsyncClient

    def factory(**kwargs):
        return original(**kwargs, transport=httpx.MockTransport(capture))

    monkeypatch.setattr(httpx, "AsyncClient", factory)
    request_options = {"json": {"method": "tools/call"}} if method == "POST" else {}
    async with SseClient._create_iam_http_client(auth=provider) as client:
        response = await request_within_origin(
            client, method, "https://mcp.cn-north-4.myhuaweicloud.com/entry", **request_options)
    if status == 303:
        assert response.status_code == 303
        assert len(sent) == 1
        with pytest.raises(httpx.HTTPStatusError):
            response.raise_for_status()
        return
    assert response.status_code == 200
    assert len(sent) == 2
    assert sent[1].method == method
    assert sent[1].content == sent[0].content
    assert sent[1].headers["Authorization"].endswith(SIGNATURES[algorithm, method])
    assert sent[1].headers["X-Security-Token"] == "fixture-token"


@pytest.mark.parametrize("changes", [
    {"kind": "unknown"}, {"algorithm": []}, {"algorithm": "unknown"},
    {"secret_key": ""}, {"security_token": "bad\r\nfixture-token"},
    {"allowed_domains": []}, {"allowed_domains": ["*.myhuaweicloud.com"]},
    {"require_trusted_domain": False}, {"algorithm": "V11-HMAC-SHA256"},
    {"v3_credential": {"access_key": "v3-ak", "secret_key": 123, "security_token": "fixture-token"}},
])
def test_invalid_config_fails_without_echoing_credentials(changes):
    with pytest.raises(BaseError) as error:
        HuaweiCloudIamAuthConfig(**{**iam_descriptor(), **changes})
    assert "fixture-sk" not in str(error.value)
    assert "fixture-token" not in str(error.value)


@pytest.mark.parametrize("client_type", ["stdio", "streamable-http", "openapi"])
def test_other_transports_reject_descriptor(client_type):
    with pytest.raises(BaseError, match="only supports SSE"):
        McpServerConfig(server_name="iam", server_path="https://mcp.myhuaweicloud.com/sse",
                        client_type=client_type, auth=iam_descriptor())


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [
    "https://myhuaweicloud.com.evil.test/messages", "https://evilmyhuaweicloud.com/messages",
    "https://evil.test/messages", "https://user:password@mcp.myhuaweicloud.com/messages",
    "https://127.0.0.1/messages", "https://localhost/messages",
])
async def test_untrusted_target_never_reaches_transport(target):
    descriptor = {**iam_descriptor(), "allowed_domains": ["myhuaweicloud.com", "127.0.0.1", "localhost"]}
    provider = HuaweiCloudIamProvider(HuaweiCloudIamAuthConfig(**descriptor), {}, {})
    sent = []
    def capture(request):
        sent.append(request)
        return httpx.Response(200)
    async with httpx.AsyncClient(auth=provider, transport=httpx.MockTransport(capture)) as client:
        with pytest.raises(BaseError, match="trusted domains"):
            await client.post(target)
    assert sent == []


def test_http_iam_config_is_rejected():
    with pytest.raises(BaseError, match="HTTPS"):
        McpServerConfig(server_name="iam", server_path="http://mcp.myhuaweicloud.com/sse",
                        auth=iam_descriptor())


@pytest.mark.asyncio
async def test_http_iam_request_never_reaches_transport():
    provider = HuaweiCloudIamProvider(HuaweiCloudIamAuthConfig(**iam_descriptor()), {}, {})
    sent = []

    def capture(request):
        sent.append(request)
        return httpx.Response(200)

    async with httpx.AsyncClient(auth=provider, transport=httpx.MockTransport(capture)) as client:
        with pytest.raises(BaseError, match="HTTPS"):
            await client.get("http://mcp.myhuaweicloud.com/sse")
    assert sent == []


def test_repr_does_not_show_credentials_and_provider_owns_copy():
    config = HuaweiCloudIamAuthConfig(**iam_descriptor())
    assert "fixture-ak" not in repr(config)
    assert "fixture-sk" not in repr(config)
    assert "fixture-token" not in repr(config)
    provider = HuaweiCloudIamProvider(config, {}, {})
    config.allowed_domains.clear()
    assert provider._config.allowed_domains == ["myhuaweicloud.com"]


@pytest.mark.asyncio
async def test_query_is_merged_before_signing(fixed_date):
    provider = HuaweiCloudIamProvider(HuaweiCloudIamAuthConfig(**iam_descriptor()), {},
                                      {"b": "2", "a": "one two"})
    sent = []
    def capture(request):
        sent.append(request)
        return httpx.Response(200)
    async with httpx.AsyncClient(auth=provider, transport=httpx.MockTransport(capture)) as client:
        await client.get("https://mcp.cn-north-4.myhuaweicloud.com/sse")
    assert sent[0].headers["Authorization"].endswith(SIGNATURES["SDK-HMAC-SHA256", "GET"])
