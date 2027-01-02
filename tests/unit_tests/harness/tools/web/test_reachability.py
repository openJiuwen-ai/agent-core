# coding: utf-8

"""Unit tests for the endpoint reachability cache used by the web tools."""

from types import SimpleNamespace
from urllib.request import getproxies_environment

import aiohttp
import pytest

from openjiuwen.harness.tools.web import _http, _reachability
from openjiuwen.harness.tools.web._quality import WebContentError
from openjiuwen.harness.tools.web.fetch_webpage import WebFetchWebpageTool, _FetchRequest
from openjiuwen.harness.tools.web.free_search import (
    WebFreeSearchTool,
    _engine_host,
    _FreeSearchRequest,
)


class _FakeClock:
    """Controllable stand-in for ``time.monotonic``."""

    def __init__(self, start: float = 1000.0):
        self.now = start

    def monotonic(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture()
def reach_state(monkeypatch):
    """Isolate the process-local cache, proxy env, and drive time with a fake clock."""
    _reachability._dead_until.clear()
    _reachability._attempts.clear()
    clock = _FakeClock()
    monkeypatch.setattr(_reachability.time, "monotonic", clock.monotonic)
    # Ignore OS/registry proxies during unit tests while still honoring monkeypatched env vars.
    monkeypatch.setattr(_http, "getproxies", getproxies_environment)
    monkeypatch.setattr(_http, "proxy_bypass", lambda _host: False)
    for key in (
        "WEB_PROXY_URL",
        "FREE_SEARCH_PROXY_URL",
        "FREE_SEARCH_DDG_URL",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "http_proxy",
        "https_proxy",
        "NO_PROXY",
        "no_proxy",
    ):
        monkeypatch.delenv(key, raising=False)
    yield clock
    _reachability._dead_until.clear()
    _reachability._attempts.clear()


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://HTML.DuckDuckGo.com/html/?q=x", "html.duckduckgo.com"),
        ("https://user:pw@Example.COM:8443/path", "example.com"),
        ("http://[::1]:8080/", "::1"),
        ("https://www.bing.com/search?q=x", "www.bing.com"),
        ("not a url", ""),
        ("", ""),
        ("http://[::1", ""),  # unterminated IPv6 literal raises ValueError
    ],
)
def test_host_from_extracts_lowercased_host(url, expected):
    assert _reachability.host_from(url) == expected


def test_mark_dead_follows_backoff_ladder(reach_state):
    host = "dead.example"
    for step in (300, 900, 3600, 21600):
        _reachability.mark_dead(host)
        assert _reachability.is_dead(host)
        reach_state.advance(step - 1)
        assert _reachability.is_dead(host)
        reach_state.advance(2)
        assert not _reachability.is_dead(host)

    # Beyond the ladder the backoff stays capped at the last step.
    _reachability.mark_dead(host)
    _reachability.mark_dead(host)
    reach_state.advance(21600 - 1)
    assert _reachability.is_dead(host)
    reach_state.advance(2)
    assert not _reachability.is_dead(host)


def test_mark_alive_clears_state_and_resets_ladder(reach_state):
    host = "healing.example"
    _reachability.mark_dead(host)
    _reachability.mark_dead(host)  # second failure would back off 900s
    _reachability.mark_alive(host)
    assert not _reachability.is_dead(host)

    # A success resets the ladder, so the next failure backs off 300s only.
    _reachability.mark_dead(host)
    reach_state.advance(301)
    assert not _reachability.is_dead(host)


def test_empty_host_and_case_normalization(reach_state):
    _reachability.mark_dead("")
    assert not _reachability.is_dead("")

    _reachability.mark_dead("Example.COM")
    assert _reachability.is_dead("example.com")
    assert _reachability.is_dead("EXAMPLE.com")


@pytest.mark.parametrize(
    ("engine", "expected"),
    [
        ("duckduckgo", "html.duckduckgo.com"),
        ("duckduckgo-jina", "r.jina.ai"),
        ("bing", "www.bing.com"),
        ("baidu-scholar", "xueshu.baidu.com"),
        ("baidu-web", "www.baidu.com"),
        ("cnki", "kns.cnki.net"),
        ("wanfang", "s.wanfangdata.com.cn"),
        ("unknown-engine", ""),
    ],
)
def test_engine_host_mapping(engine, expected):
    assert _engine_host(engine) == expected


class _EngineRecorder:
    """Records which free-search engines a fallback pass actually attempts."""

    def __init__(self):
        self.attempted: list[str] = []

    def stub(self, name: str):
        async def _run(session, query, max_results, timeout_seconds, **kwargs):
            self.attempted.append(name)
            return []

        return _run


@pytest.mark.asyncio
async def test_dead_engines_skipped_and_all_dead_guardrail(monkeypatch, reach_state):
    recorder = _EngineRecorder()
    monkeypatch.setattr(WebFreeSearchTool, "_search_duckduckgo", recorder.stub("duckduckgo"))
    monkeypatch.setattr(WebFreeSearchTool, "_search_duckduckgo_via_jina", recorder.stub("duckduckgo-jina"))
    monkeypatch.setattr(WebFreeSearchTool, "_search_bing", recorder.stub("bing"))

    request = _FreeSearchRequest(
        session=None,
        query="example query",
        max_results=5,
        timeout_seconds=10,
        enabled_engines=("duckduckgo", "bing"),
    )

    # Nothing marked dead: every configured engine is attempted.
    with pytest.raises(WebContentError):
        await WebFreeSearchTool._search_free(request)
    assert recorder.attempted == ["duckduckgo", "duckduckgo-jina", "bing"]

    # One dead host: only its engine is skipped, the rest still run.
    recorder.attempted.clear()
    _reachability.mark_dead("html.duckduckgo.com")
    with pytest.raises(WebContentError):
        await WebFreeSearchTool._search_free(request)
    assert recorder.attempted == ["duckduckgo-jina", "bing"]

    # All dead: the guardrail retries everything so the state can self-heal.
    recorder.attempted.clear()
    _reachability.mark_dead("r.jina.ai")
    _reachability.mark_dead("www.bing.com")
    with pytest.raises(WebContentError):
        await WebFreeSearchTool._search_free(request)
    assert recorder.attempted == ["duckduckgo", "duckduckgo-jina", "bing"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("proxy_url", "env_proxy"),
    [
        ("http://task-proxy.invalid:8080", None),
        (None, "http://web-proxy.invalid:8080"),
    ],
)
async def test_explicit_proxy_connect_timeout_neither_falls_back_nor_marks_dead(
    monkeypatch, reach_state, proxy_url, env_proxy
):
    if env_proxy is not None:
        monkeypatch.setenv("WEB_PROXY_URL", env_proxy)
    calls = []

    async def failing_do_request(session, method, url, **kwargs):
        calls.append((session, kwargs["proxy"]))
        raise aiohttp.ConnectionTimeoutError("proxy connect timed out")

    monkeypatch.setattr(_http, "_do_request", failing_do_request)
    session = SimpleNamespace(trust_env=True)
    with pytest.raises(aiohttp.ConnectionTimeoutError):
        await _http.request(
            session,
            "GET",
            "https://www.bing.com/search?q=test",
            timeout_seconds=10,
            proxy_url=proxy_url,
        )
    assert len(calls) == 1
    assert not _reachability.is_dead("www.bing.com")


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback_outcome", ["succeed", "timeout", "budget_exhausted"])
async def test_env_proxy_connect_timeout_retries_directly_before_marking_dead(
    monkeypatch, reach_state, fallback_outcome
):
    monkeypatch.setenv("HTTPS_PROXY", "http://env-proxy.invalid:8080")
    if fallback_outcome == "budget_exhausted":
        ticks = iter((10.0, 21.0))
    else:
        ticks = iter((10.0, 14.0))
    monkeypatch.setattr(_http, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    calls = []

    async def scripted_do_request(session, method, url, **kwargs):
        calls.append((getattr(session, "trust_env", None), kwargs["timeout"].total))
        if len(calls) == 1:
            raise aiohttp.ConnectionTimeoutError("env proxy connect timed out")
        if fallback_outcome == "timeout":
            raise aiohttp.ConnectionTimeoutError("direct connect timed out")
        return 200, {}, b"ok", url, False

    monkeypatch.setattr(_http, "_do_request", scripted_do_request)
    session = SimpleNamespace(trust_env=True)
    url = "https://www.bing.com/search?q=test"

    if fallback_outcome == "succeed":
        resp = await _http.request(session, "GET", url, timeout_seconds=10)
        assert resp[2] == b"ok"
        assert calls == [(True, 10), (False, 6)]
        assert not _reachability.is_dead("www.bing.com")
    elif fallback_outcome == "timeout":
        with pytest.raises(aiohttp.ConnectionTimeoutError):
            await _http.request(session, "GET", url, timeout_seconds=10)
        assert calls == [(True, 10), (False, 6)]
        assert _reachability.is_dead("www.bing.com")
    else:
        with pytest.raises(TimeoutError, match="budget exhausted"):
            await _http.request(session, "GET", url, timeout_seconds=10)
        assert calls == [(True, 10)]
        assert not _reachability.is_dead("www.bing.com")


@pytest.mark.asyncio
async def test_env_proxy_error_fallback_connect_timeout_marks_dead(monkeypatch, reach_state):
    monkeypatch.setenv("HTTPS_PROXY", "http://env-proxy.invalid:8080")
    attempts = 0

    async def scripted_do_request(session, method, url, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise aiohttp.ClientHttpProxyError(request_info=None, history=(), status=502)
        raise aiohttp.ConnectionTimeoutError("direct connect timed out")

    monkeypatch.setattr(_http, "_do_request", scripted_do_request)
    session = SimpleNamespace(trust_env=True)
    with pytest.raises(aiohttp.ConnectionTimeoutError):
        await _http.request(session, "GET", "https://www.bing.com/search?q=test", timeout_seconds=10)
    assert attempts == 2
    assert _reachability.is_dead("www.bing.com")


@pytest.mark.asyncio
async def test_proxied_success_does_not_clear_direct_dead_mark(monkeypatch, reach_state):
    _reachability.mark_dead("html.duckduckgo.com")

    async def ok_do_request(session, method, url, **kwargs):
        return 200, {}, b"ok", url, False

    monkeypatch.setattr(_http, "_do_request", ok_do_request)
    session = SimpleNamespace(trust_env=True)
    url = "https://html.duckduckgo.com/html/?q=test"

    # Explicit proxy success must not clear the direct-egress dead mark.
    await _http.request(session, "GET", url, timeout_seconds=10, proxy_url="http://task-proxy.invalid:8080")
    assert _reachability.is_dead("html.duckduckgo.com")

    # Environment proxy success must not clear the direct-egress dead mark either.
    monkeypatch.setenv("HTTPS_PROXY", "http://env-proxy.invalid:8080")
    await _http.request(session, "GET", url, timeout_seconds=10)
    assert _reachability.is_dead("html.duckduckgo.com")

    # Direct success self-heals the direct-egress dead mark.
    monkeypatch.delenv("HTTPS_PROXY")
    await _http.request(session, "GET", url, timeout_seconds=10)
    assert not _reachability.is_dead("html.duckduckgo.com")


@pytest.mark.asyncio
async def test_proxied_search_and_fetch_ignore_direct_dead_cache(monkeypatch, reach_state):
    _reachability.mark_dead("html.duckduckgo.com")
    _reachability.mark_dead("r.jina.ai")

    # 1. Free search with a task-scoped proxy still attempts all configured engines.
    recorder = _EngineRecorder()
    monkeypatch.setattr(WebFreeSearchTool, "_search_duckduckgo", recorder.stub("duckduckgo"))
    monkeypatch.setattr(WebFreeSearchTool, "_search_duckduckgo_via_jina", recorder.stub("duckduckgo-jina"))
    monkeypatch.setattr(WebFreeSearchTool, "_search_bing", recorder.stub("bing"))
    request = _FreeSearchRequest(
        session=None,
        query="example query",
        max_results=5,
        timeout_seconds=10,
        proxy_url="http://session-proxy.invalid:8080",
        enabled_engines=("duckduckgo", "bing"),
    )
    with pytest.raises(WebContentError):
        await WebFreeSearchTool._search_free(request)
    assert recorder.attempted == ["duckduckgo", "duckduckgo-jina", "bing"]

    # 2. Fetch webpage skips jina reader when direct, but still uses it when proxied.
    reader_calls = []

    async def fake_request(session, method, url, **kwargs):
        return (
            200,
            {"Content-Type": "text/html"},
            b'<title>Shell</title><body><div id="app"></div><script src="app.js"></script></body>',
            url,
            False,
        )

    async def fake_jina(session, url, timeout_seconds, byte_cap, proxy_url=None):
        reader_calls.append(proxy_url)
        return {"url": url, "status_code": 200, "title": "Shell", "content": "Rendered", "truncated": False}

    monkeypatch.setattr(_http, "request", fake_request)
    monkeypatch.setattr(WebFetchWebpageTool, "_fetch_via_jina_reader", fake_jina)

    with pytest.raises(ValueError, match="reader proxy is currently unreachable"):
        await WebFetchWebpageTool._fetch_webpage(
            _FetchRequest(session=None, url="https://target.example/page", timeout_seconds=10, byte_cap=65536)
        )
    assert reader_calls == []

    data = await WebFetchWebpageTool._fetch_webpage(
        _FetchRequest(
            session=None,
            url="https://target.example/page",
            timeout_seconds=10,
            byte_cap=65536,
            proxy_url="http://session-proxy.invalid:8080",
        )
    )
    assert data["content"] == "Rendered"
    assert reader_calls == ["http://session-proxy.invalid:8080"]


@pytest.mark.asyncio
async def test_direct_connect_timeout_only_tracks_fixed_endpoints(monkeypatch, reach_state):
    async def timeout_do_request(session, method, url, **kwargs):
        raise aiohttp.ConnectionTimeoutError("connect timed out")

    monkeypatch.setattr(_http, "_do_request", timeout_do_request)
    session = SimpleNamespace(trust_env=True)

    # Arbitrary user fetch URLs and paid-search endpoints have no is_dead consumer
    # and must never populate the reachability cache.
    for url in (
        "https://arbitrary-user-site.example/article",
        "https://api.perplexity.ai/chat/completions",
    ):
        with pytest.raises(aiohttp.ConnectionTimeoutError):
            await _http.request(session, "GET", url, timeout_seconds=10)
    assert _reachability._dead_until == {}
    assert _reachability._attempts == {}

    # Tracked fixed endpoints are cached on direct connect timeout.
    with pytest.raises(aiohttp.ConnectionTimeoutError):
        await _http.request(session, "GET", "https://www.bing.com/search?q=x", timeout_seconds=10)
    assert _reachability.is_dead("www.bing.com")

    # Custom DuckDuckGo endpoint overrides are also recognized dynamically.
    monkeypatch.setenv("FREE_SEARCH_DDG_URL", "https://ddg-mirror.example/html/")
    with pytest.raises(aiohttp.ConnectionTimeoutError):
        await _http.request(session, "GET", "https://ddg-mirror.example/html/?q=x", timeout_seconds=10)
    assert _reachability.is_dead("ddg-mirror.example")


def test_cache_eviction_caps_size_without_breaking_backoff_ladder(monkeypatch, reach_state):
    monkeypatch.setattr(_reachability, "_MAX_ENTRIES", 3)

    # Fill to capacity: a expires before b/c, so adding d evicts expired a first.
    _reachability.mark_dead("a.example")
    reach_state.advance(100)
    _reachability.mark_dead("b.example")
    _reachability.mark_dead("c.example")
    reach_state.advance(201)  # a expired (301s elapsed); b/c still have 99s left
    _reachability.mark_dead("d.example")
    assert set(_reachability._dead_until) == {"b.example", "c.example", "d.example"}
    assert set(_reachability._attempts) == {"b.example", "c.example", "d.example"}

    # Touch b to refresh its recency, then add e while all 3 are active -> LRU c is evicted.
    _reachability.mark_dead("b.example")
    _reachability.mark_dead("e.example")
    assert set(_reachability._dead_until) == {"d.example", "b.example", "e.example"}
    assert set(_reachability._attempts) == {"d.example", "b.example", "e.example"}

    # Half-open re-failure of an already-present host at capacity still escalates its ladder.
    _reachability._dead_until.clear()
    _reachability._attempts.clear()
    _reachability.mark_dead("h1.example")
    _reachability.mark_dead("h2.example")
    for step in (300, 900, 3600, 21600):
        _reachability.mark_dead("ladder.example")
        assert _reachability.is_dead("ladder.example")
        reach_state.advance(step - 1)
        assert _reachability.is_dead("ladder.example")
        reach_state.advance(2)
        assert not _reachability.is_dead("ladder.example")
