# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""华为云 IAM 描述符与逐请求鉴权，遵循 Relay 的 UNSIGNED-PAYLOAD 契约。"""

import hashlib
import hmac
import ipaddress
from datetime import datetime, timezone
from typing import Any, Literal
from collections.abc import AsyncGenerator
from urllib.parse import quote, unquote

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error


class HuaweiCloudIamAuthConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    kind: Literal["huawei_cloud_iam"]
    algorithm: Literal["SDK-HMAC-SHA256", "V11-HMAC-SHA256"]
    access_key: str = Field(repr=False)
    secret_key: str = Field(repr=False)
    security_token: str = Field(repr=False)
    project_id: str | None = None
    region_id: str | None = None
    allowed_domains: list[str]
    require_trusted_domain: Literal[True]
    v3_credential: dict[str, str] | None = Field(default=None, repr=False)

    @model_validator(mode="before")
    @classmethod
    def validate_descriptor(cls, value: Any) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise build_error(StatusCode.TOOL_MCP_AUTH_CONFIG_ERROR, reason="auth must be an IAM descriptor")
        allowed = set(cls.model_fields)
        if set(value) - allowed or value.get("kind") != "huawei_cloud_iam":
            raise build_error(StatusCode.TOOL_MCP_AUTH_CONFIG_ERROR, reason="unsupported auth descriptor")
        algorithm = value.get("algorithm")
        if not isinstance(algorithm, str) or algorithm not in {"SDK-HMAC-SHA256", "V11-HMAC-SHA256"}:
            raise build_error(StatusCode.TOOL_MCP_AUTH_CONFIG_ERROR, reason="unsupported IAM algorithm")
        required = ["access_key", "secret_key", "security_token"]
        if algorithm == "V11-HMAC-SHA256":
            required.append("region_id")
        for name in required:
            if not isinstance(value.get(name), str) or not value[name].strip():
                raise build_error(StatusCode.TOOL_MCP_AUTH_CONFIG_ERROR, reason=f"missing {name}")
        for name in ("access_key", "secret_key", "security_token", "project_id", "region_id"):
            item = value.get(name)
            if item is None:
                continue
            if not isinstance(item, str) or any(c in item for c in "\r\n\0") or not item.isascii():
                raise build_error(StatusCode.TOOL_MCP_AUTH_CONFIG_ERROR, reason=f"invalid {name}")
        domains = value.get("allowed_domains")
        if value.get("require_trusted_domain") is not True or not isinstance(domains, list) or not domains:
            raise build_error(StatusCode.TOOL_MCP_AUTH_CONFIG_ERROR, reason="trusted domains must be enforced")
        for domain in domains:
            if not isinstance(domain, str) or not domain or any(
                not part or not all(c.isascii() and (c.isalnum() or c == "-") for c in part)
                for part in domain.split(".")
            ):
                raise build_error(StatusCode.TOOL_MCP_AUTH_CONFIG_ERROR, reason="invalid trusted domain")
        v3 = value.get("v3_credential")
        if v3 is not None:
            if not isinstance(v3, dict) or set(v3) != {
                "access_key", "secret_key", "security_token"
            } or any(
                not isinstance(v3.get(name), str) or not v3[name].strip()
                or not v3[name].isascii() or any(c in v3[name] for c in "\r\n\0")
                for name in ("access_key", "secret_key", "security_token")
            ):
                raise build_error(StatusCode.TOOL_MCP_AUTH_CONFIG_ERROR, reason="invalid v3 credential")
        return {**value, "allowed_domains": [d.lower() for d in domains]}

    def ensure_target(self, url: httpx.URL) -> None:
        if url.scheme != "https":
            raise build_error(StatusCode.TOOL_MCP_AUTH_CALL_FAILED, reason="IAM target must use HTTPS")
        host = url.host.lower().rstrip(".")
        try:
            ipaddress.ip_address(host)
            is_ip = True
        except ValueError:
            is_ip = False
        if is_ip or host == "localhost" or url.userinfo:
            raise build_error(StatusCode.TOOL_MCP_AUTH_CALL_FAILED, reason="target is outside trusted domains")
        if not any(
            host == domain or host.endswith("." + domain) for domain in self.allowed_domains
        ):
            # URL 查询串可能含会话或凭据，异常仅记录原因。
            raise build_error(StatusCode.TOOL_MCP_AUTH_CALL_FAILED, reason="target is outside trusted domains")


_IAM_HEADERS = {"authorization", "x-sdk-date", "x-security-token", "x-project-id", "x-sdk-content-sha256"}


class HuaweiCloudIamProvider(httpx.Auth):
    def __init__(self, config: HuaweiCloudIamAuthConfig, headers: dict, query: dict):
        self._config = config.model_copy(deep=True)
        self._headers = {k: v for k, v in headers.items() if k.lower() not in _IAM_HEADERS}
        self._query = dict(query)

    async def async_auth_flow(self, request: httpx.Request) -> AsyncGenerator[httpx.Request, httpx.Response]:
        await self.prepare_request(request)
        yield request

    async def prepare_request(self, request: httpx.Request) -> None:
        config = self._config
        config.ensure_target(request.url)
        request.headers.update(self._headers)
        if self._query:
            request.url = request.url.copy_merge_params(self._query)
        for name in _IAM_HEADERS:
            request.headers.pop(name, None)
        sdk_date = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        request.headers["X-Sdk-Date"] = sdk_date
        request.headers["X-Security-Token"] = config.security_token.strip()
        request.headers["X-Sdk-Content-Sha256"] = "UNSIGNED-PAYLOAD"
        if config.project_id:
            request.headers["X-Project-ID"] = config.project_id.strip()
        signed_headers = "x-sdk-content-sha256;x-sdk-date"
        path = request.url.raw_path.split(b"?", 1)[0].decode("ascii")
        uri = "/".join(quote(unquote(part), safe="~") for part in path.split("/"))
        if not uri.endswith("/"):
            uri += "/"
        query = "&".join(f"{quote(k, safe='~')}={quote(v, safe='~')}"
                         for k, v in sorted(request.url.params.multi_items()))
        canonical = "\n".join([
            request.method.upper(), uri, query,
            f"x-sdk-content-sha256:UNSIGNED-PAYLOAD\nx-sdk-date:{sdk_date}\n",
            signed_headers, "UNSIGNED-PAYLOAD",
        ])
        digest = hashlib.sha256(canonical.encode()).hexdigest()
        algorithm = config.algorithm
        access_key = config.access_key.strip()
        secret = config.secret_key.strip().encode()
        if algorithm == "V11-HMAC-SHA256":
            scope = f"{sdk_date[:8]}/{config.region_id.strip()}/apic"
            prk = hmac.digest(access_key.encode(), secret, "sha256")
            secret = hmac.digest(prk, scope.encode() + b"\x01", "sha256").hex().encode()
            string_to_sign = f"{algorithm}\n{sdk_date}\n{scope}\n{digest}"
            identity = f"Credential={access_key}/{scope}"
        else:
            string_to_sign = f"{algorithm}\n{sdk_date}\n{digest}"
            identity = f"Access={access_key}"
        signature = hmac.new(secret, string_to_sign.encode(), hashlib.sha256).hexdigest()
        request.headers["Authorization"] = (
            f"{algorithm} {identity}, SignedHeaders={signed_headers}, Signature={signature}"
        )
