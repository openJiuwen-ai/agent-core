# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Reader-proxy requests must not claim to be a browser.

Cloudflare in front of ``r.jina.ai`` answers a client that presents a desktop
Chrome User-Agent but a Python TLS handshake with HTTP 403.  The search
engines themselves have the opposite relationship: they challenge the neutral
User-Agent and serve the browser one.  The two request shapes therefore cannot
share a single header constant.
"""

import pytest

from openjiuwen.harness.tools.web import _common, _http, fetch_webpage
from openjiuwen.harness.tools.web.free_search import WebFreeSearchTool

_BROWSER_USER_AGENT = _common._USER_AGENT
_READER_USER_AGENT = "Mozilla/5.0"


def _capturing_request(seen, body=b"ok"):
    async def request(session, method, url, **kwargs):
        seen.append((url, dict(kwargs.get("headers") or {})))
        return 200, {}, body, url, False

    return request


@pytest.mark.asyncio
async def test_duckduckgo_jina_search_uses_the_neutral_reader_agent(monkeypatch):
    seen = []
    monkeypatch.setattr(_http, "request", _capturing_request(seen, b"No results."))
    async with _http.new_session() as session:
        try:
            await WebFreeSearchTool._search_duckduckgo_via_jina(session, "Python", 10, 10)
        except Exception:
            # The response body is not a result list; only the request shape is under test.
            pass
    assert len(seen) == 1
    url, headers = seen[0]
    assert url.startswith("https://r.jina.ai/")
    assert headers["User-Agent"] == _READER_USER_AGENT
    assert headers["User-Agent"] != _BROWSER_USER_AGENT


@pytest.mark.asyncio
async def test_webpage_reader_fallback_uses_the_neutral_reader_agent(monkeypatch):
    seen = []
    monkeypatch.setattr(
        _http,
        "request",
        _capturing_request(seen, b"Title: Example\n\nMarkdown Content:\nHello."),
    )
    async with _http.new_session() as session:
        await fetch_webpage.WebFetchWebpageTool._fetch_via_jina_reader(
            session,
            "https://example.invalid/page",
            10,
            65536,
        )
    assert len(seen) == 1
    url, headers = seen[0]
    assert url == "https://r.jina.ai/https://example.invalid/page"
    assert headers["User-Agent"] == _READER_USER_AGENT


@pytest.mark.parametrize(
    "runner",
    [
        WebFreeSearchTool._search_duckduckgo,
        WebFreeSearchTool._search_bing,
    ],
)
@pytest.mark.asyncio
async def test_search_engines_keep_the_browser_agent(monkeypatch, runner):
    seen = []
    monkeypatch.setattr(_http, "request", _capturing_request(seen, b"<html></html>"))
    async with _http.new_session() as session:
        try:
            await runner(session, "Python", 10, 10)
        except Exception:
            pass
    assert len(seen) == 1
    _url, headers = seen[0]
    assert headers["User-Agent"] == _BROWSER_USER_AGENT


@pytest.mark.asyncio
async def test_direct_page_fetch_keeps_the_browser_agent(monkeypatch):
    seen = []
    monkeypatch.setattr(
        _http,
        "request",
        _capturing_request(seen, b"<html><head><title>Doc</title></head><body>" + b"body " * 400 + b"</body></html>"),
    )
    async with _http.new_session() as session:
        try:
            await fetch_webpage.WebFetchWebpageTool._fetch_webpage(
                fetch_webpage._FetchRequest(
                    session=session,
                    url="https://example.invalid/doc",
                    timeout_seconds=10,
                    byte_cap=65536,
                ),
            )
        except Exception:
            pass
    assert seen
    assert seen[0][1]["User-Agent"] == _BROWSER_USER_AGENT
