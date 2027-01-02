# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Async HTTP transport for the web tools package (aiohttp based).

A single ``request`` coroutine replaces the original synchronous
``_http_request``. It handles proxy resolution, TLS verification, a capped
streaming read (so an oversized body cannot exhaust memory), and a
trust_env=False retry that mirrors the original ProxyError fallback.
"""

from __future__ import annotations

import json
import time
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator
from urllib.parse import unquote, urlsplit, urlunsplit
from urllib.request import getproxies, proxy_bypass, proxy_bypass_environment

import aiohttp

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.harness.tools.web._common import _free_search_ssl_verify, _resolve_proxy
from openjiuwen.harness.tools.web._reachability import (
    host_from,
    is_tracked_host,
    mark_alive,
    mark_dead,
)

# Chunk size for the streaming reader.
_READ_CHUNK_SIZE = 64 * 1024
# Connect-phase timeout cap (seconds); read phase uses the caller's full budget.
_CONNECT_TIMEOUT_CAP = 10
_MAX_RESPONSE_HEADER_FIELD_SIZE = 64 * 1024


def _make_connector() -> aiohttp.TCPConnector:
    """Build a TCP connector honoring the SSL-verify configuration.

    ``ssl=True`` uses aiohttp's default verification (equivalent to requests
    ``verify=True``); ``ssl=False`` disables it when explicitly configured.
    """
    if _free_search_ssl_verify():
        return aiohttp.TCPConnector(ssl=True)
    return aiohttp.TCPConnector(ssl=False)


@asynccontextmanager
async def new_session() -> AsyncIterator[aiohttp.ClientSession]:
    """Yield a per-invoke aiohttp session.

    ``trust_env=True`` makes aiohttp honor ``HTTP(S)_PROXY``/``NO_PROXY`` when
    no explicit ``FREE_SEARCH_PROXY_URL`` is set, matching requests' default.
    """
    async with aiohttp.ClientSession(trust_env=True, connector=_make_connector()) as session:
        yield session


async def _read_capped(resp: aiohttp.ClientResponse, max_bytes: int | None) -> tuple[bytes, bool]:
    """Read a response body, stopping once ``max_bytes`` is reached.

    Args:
        resp: The aiohttp response to read.
        max_bytes: Byte ceiling; ``None`` reads the whole body.

    Returns:
        A tuple of (body bytes, truncated flag). When the body ends exactly at
        max_bytes, the next chunk (or EOF) is awaited once before deciding
        whether the response was truncated.
    """
    buf = bytearray()
    truncated = False
    iterator = resp.content.iter_chunked(_READ_CHUNK_SIZE)
    while True:
        try:
            chunk = await iterator.__anext__()
        except StopAsyncIteration:
            break
        buf.extend(chunk)
        if max_bytes is not None and len(buf) >= max_bytes:
            if len(buf) == max_bytes:
                # Body ended exactly at the ceiling: it is complete unless more
                # bytes follow, so peek the remaining stream before flagging it.
                while True:
                    try:
                        more = await iterator.__anext__()
                    except StopAsyncIteration:
                        break
                    if more:
                        truncated = True
                        break
            else:
                truncated = True
            break
    return bytes(buf), truncated


def _split_proxy_credentials(proxy: str) -> tuple[str, aiohttp.BasicAuth | None]:
    """Split inline credentials out of a proxy URL into an explicit BasicAuth.

    aiohttp ignores ``user:pass@`` embedded in a proxy URL, so authenticated
    proxies need the credentials passed separately. Returns the proxy URL with
    its userinfo removed plus a BasicAuth (or None when no credentials present).

    Args:
        proxy: The proxy URL, optionally carrying ``user:pass@`` userinfo.

    Returns:
        A tuple of (proxy URL without userinfo, BasicAuth or None).
    """
    parts = urlsplit(proxy)
    if not parts.username:
        return proxy, None
    auth = aiohttp.BasicAuth(unquote(parts.username), unquote(parts.password or ""))
    host = parts.hostname or ""
    if parts.port is not None:
        host = f"{host}:{parts.port}"
    clean = urlunsplit((parts.scheme, host, parts.path, parts.query, parts.fragment))
    return clean, auth


async def _do_request(
    session: aiohttp.ClientSession,
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None,
    json_body: dict[str, Any] | None,
    proxy: str | None,
    proxy_auth: aiohttp.BasicAuth | None,
    timeout: aiohttp.ClientTimeout,
    max_bytes: int | None,
) -> tuple[int, dict[str, str], bytes, str, bool]:
    """Issue a single request and return (status, headers, body, final_url, truncated)."""
    async with session.request(
        method,
        url,
        headers=headers,
        json=json_body,
        proxy=proxy,
        proxy_auth=proxy_auth,
        timeout=timeout,
        max_field_size=_MAX_RESPONSE_HEADER_FIELD_SIZE,
    ) as resp:
        body, truncated = await _read_capped(resp, max_bytes)
        return resp.status, dict(resp.headers), body, str(resp.url), truncated


def _has_env_proxy(url: str) -> bool:
    """Whether environment or OS proxy settings apply to ``url`` (matching trust_env=True)."""
    try:
        parts = urlsplit(url)
        scheme = (parts.scheme or "").lower()
        hostname = parts.hostname or ""
        port = parts.port
    except ValueError:
        return False
    if scheme not in {"http", "https"} or not hostname:
        return False
    proxies = getproxies()
    if not proxies.get(scheme):
        return False
    hostport = f"{hostname}:{port}" if port is not None else hostname
    if proxy_bypass_environment(hostport, proxies) or proxy_bypass(hostname):
        return False
    return True


def uses_proxy(
    url: str,
    proxy_url: str | None = None,
    *,
    session: aiohttp.ClientSession | None = None,
) -> bool:
    """Whether requesting ``url`` will go through an explicit or environment proxy."""
    if _resolve_proxy(url, proxy_url) is not None:
        return True
    trust_env = getattr(session, "trust_env", True) if session is not None else True
    return bool(trust_env) and _has_env_proxy(url)


def _record_dead(url: str) -> None:
    """Mark a tracked endpoint dead after a direct connect-phase timeout."""
    host = host_from(url)
    if is_tracked_host(host):
        mark_dead(host)


def _record_alive(url: str) -> None:
    """Clear dead state for a tracked endpoint after a direct response."""
    host = host_from(url)
    if is_tracked_host(host):
        mark_alive(host)


async def _retry_direct(
    method_up: str,
    url: str,
    *,
    headers: dict[str, str] | None,
    json_body: dict[str, Any] | None,
    max_bytes: int | None,
    timeout_seconds: float,
    started_at: float,
) -> tuple[int, dict[str, str], bytes, str, bool]:
    """Retry a failed env-proxied request directly without env proxies."""
    remaining = timeout_seconds - (time.monotonic() - started_at)
    if remaining <= 0:
        raise TimeoutError("HTTP request budget exhausted before proxy fallback") from None
    timeout = aiohttp.ClientTimeout(
        total=remaining,
        sock_connect=min(remaining, _CONNECT_TIMEOUT_CAP),
        sock_read=remaining,
    )
    async with aiohttp.ClientSession(trust_env=False, connector=_make_connector()) as fallback:
        try:
            resp = await _do_request(
                fallback,
                method_up,
                url,
                headers=headers,
                json_body=json_body,
                proxy=None,
                proxy_auth=None,
                timeout=timeout,
                max_bytes=max_bytes,
            )
        except aiohttp.ConnectionTimeoutError:
            _record_dead(url)
            raise
    _record_alive(url)
    return resp


async def request(
    session: aiohttp.ClientSession,
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
    timeout_seconds: float,
    max_bytes: int | None = None,
    proxy_url: str | None = None,
) -> tuple[int, dict[str, str], bytes, str, bool]:
    """Perform an HTTP request, retrying without env proxies on a proxy error.

    Args:
        session: The aiohttp session to use for the primary attempt.
        method: HTTP method (case-insensitive).
        url: Target URL.
        headers: Optional request headers.
        json_body: Optional JSON request body (POST).
        timeout_seconds: Total timeout budget; also used for the read phase.
        max_bytes: Optional byte ceiling for the response body.
        proxy_url: Optional task-scoped proxy.  When omitted, the existing
            WEB_PROXY_URL/FREE_SEARCH_PROXY_URL environment configuration is
            used.

    Returns:
        A tuple of (status, headers, body bytes, final URL, truncated flag).
    """
    method_up = method.upper()
    started_at = time.monotonic()
    proxy = _resolve_proxy(url, proxy_url)
    env_proxy = (
        proxy is None
        and bool(getattr(session, "trust_env", False))
        and _has_env_proxy(url)
    )
    proxy_auth: aiohttp.BasicAuth | None = None
    if proxy is not None:
        # aiohttp ignores inline credentials in the proxy URL; carry them in an
        # explicit BasicAuth so authenticated proxies (corporate gateways) work.
        proxy, proxy_auth = _split_proxy_credentials(proxy)
    timeout = aiohttp.ClientTimeout(
        total=timeout_seconds,
        sock_connect=min(timeout_seconds, _CONNECT_TIMEOUT_CAP),
        sock_read=timeout_seconds,
    )
    try:
        resp = await _do_request(
            session,
            method_up,
            url,
            headers=headers,
            json_body=json_body,
            proxy=proxy,
            proxy_auth=proxy_auth,
            timeout=timeout,
            max_bytes=max_bytes,
        )
    except (aiohttp.ClientProxyConnectionError, aiohttp.ClientHttpProxyError):
        # The *proxy* is unreachable, not the target host, so the target is not
        # marked dead. When no explicit proxy was requested, retry directly.
        if proxy is not None:
            raise
        return await _retry_direct(
            method_up,
            url,
            headers=headers,
            json_body=json_body,
            max_bytes=max_bytes,
            timeout_seconds=timeout_seconds,
            started_at=started_at,
        )
    except aiohttp.ConnectionTimeoutError:
        if proxy is not None:
            # Connect timeout may belong to the explicit proxy or its egress
            # route: neither fall back to direct nor poison the direct cache.
            raise
        if env_proxy:
            # aiohttp raises ConnectionTimeoutError when connecting to an env
            # proxy times out; retry directly before blaming the target host.
            return await _retry_direct(
                method_up,
                url,
                headers=headers,
                json_body=json_body,
                max_bytes=max_bytes,
                timeout_seconds=timeout_seconds,
                started_at=started_at,
            )
        # Direct connect phase timed out: remember the tracked host as dead.
        _record_dead(url)
        raise
    if proxy is None and not env_proxy:
        _record_alive(url)
    return resp


def format_http_error_reason(status: int, body: bytes) -> str:
    """Format an HTTP error reason that includes the response body.

    Args:
        status: HTTP status code.
        body: Raw response body bytes.

    Returns:
        A reason string like ``"HTTP 404; response body: ..."``, or ``""`` when
        ``status`` is below 400 (i.e. not an error). Centralizing this lets the
        search path and the fetch path share one body-rendering rule while
        raising their own scope-appropriate status codes.
    """
    if status < 400:
        return ""
    text = ""
    try:
        text = json.dumps(json.loads(body), ensure_ascii=False)
    except (ValueError, TypeError):
        text = (body.decode("utf-8", errors="replace") or "").strip()
    reason = f"HTTP {status}"
    if text:
        reason = f"{reason}; response body: {text[:1000]}"
    return reason


def raise_for_status_with_body(status: int, body: bytes, *, engine: str) -> None:
    """Raise a web-search engine error that includes the response body.

    Args:
        status: HTTP status code.
        body: Raw response body bytes.
        engine: Engine/provider name for the error message.

    Raises:
        BaseError: ``TOOL_WEB_SEARCH_ENGINE_ERROR`` when status is >= 400.
    """
    reason = format_http_error_reason(status, body)
    if not reason:
        return
    raise build_error(StatusCode.TOOL_WEB_SEARCH_ENGINE_ERROR, engine=engine, reason=reason)
