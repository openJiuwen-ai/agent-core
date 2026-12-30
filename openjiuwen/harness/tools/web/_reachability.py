# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""In-process endpoint reachability cache for the web tools package.

The web tools call a small, fixed set of network endpoints (the free-search
engines and the jina.ai reader proxy). When one of them is unreachable at the
network layer (a connect-phase failure), every call that touches it pays the
full connect timeout before learning it is dead. This module remembers that
verdict for a bounded time so later calls skip a dead endpoint immediately.

Only a *real* direct (non-proxied) request failing to connect marks a tracked
endpoint dead; there is no active probing, and proxied requests neither write
to nor are skipped by this cache so per-task/env proxies cannot misattribute
proxy timeouts or affect other sessions. A host is considered reachable again
once its backoff deadline has passed, at which point the next real request
acts as the half-open probe (success clears the mark, failure extends the
backoff).

The cache is bounded by ``_MAX_ENTRIES`` (expired-first, then LRU eviction),
process-local, and lock-free: the web tools run on a single asyncio event
loop, so the state is only ever mutated from that one thread.
"""

from __future__ import annotations

import time
from urllib.parse import urlsplit

from openjiuwen.harness.tools.web._common import _duckduckgo_search_url

# Backoff ladder applied after consecutive connect-phase failures. The first
# level is short so a transient blip self-heals quickly; each repeated failure
# pushes the next retry further out, capped at six hours.
_BACKOFF_SECONDS = (300, 900, 3600, 21600)
# Defense-in-depth ceiling on cached hosts so even direct callers cannot grow
# the process-local maps without bound.
_MAX_ENTRIES = 128

# Fixed endpoints that have ``is_dead`` consumers (free-search engines and the
# jina.ai reader proxy). Kept here as a single source of truth so writers and
# consumers never drift apart.
JINA_READER_HOST = "r.jina.ai"
BING_HOST = "www.bing.com"
DOMESTIC_ENGINE_HOSTS: dict[str, str] = {
    "baidu-scholar": "xueshu.baidu.com",
    "baidu-web": "www.baidu.com",
    "cnki": "kns.cnki.net",
    "wanfang": "s.wanfangdata.com.cn",
}
_STATIC_TRACKED_HOSTS = frozenset({JINA_READER_HOST, BING_HOST, *DOMESTIC_ENGINE_HOSTS.values()})

# host -> monotonic deadline after which the host may be retried again.
_dead_until: dict[str, float] = {}
# host -> number of consecutive connect-phase failures seen so far.
_attempts: dict[str, int] = {}


def host_from(url: str) -> str:
    """Return the lower-cased host of ``url``, or ``""`` when it has none."""
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def is_tracked_host(host: str) -> bool:
    """Whether ``host`` is a fixed web-tool endpoint with an ``is_dead`` consumer."""
    normalized = (host or "").lower()
    if not normalized:
        return False
    if normalized in _STATIC_TRACKED_HOSTS:
        return True
    ddg_host = host_from(_duckduckgo_search_url("q"))
    return bool(ddg_host) and normalized == ddg_host


def _evict_if_needed(now: float, incoming_host: str) -> None:
    """Keep the cache bounded without dropping ``incoming_host``'s backoff state."""
    if incoming_host in _dead_until or len(_dead_until) < _MAX_ENTRIES:
        return
    expired = [h for h, deadline in _dead_until.items() if h != incoming_host and now >= deadline]
    for h in expired:
        _dead_until.pop(h, None)
        _attempts.pop(h, None)
    while len(_dead_until) >= _MAX_ENTRIES:
        oldest = next(iter(_dead_until))
        _dead_until.pop(oldest, None)
        _attempts.pop(oldest, None)


def is_dead(host: str) -> bool:
    """Whether ``host`` is currently marked unreachable."""
    return time.monotonic() < _dead_until.get((host or "").lower(), 0.0)


def mark_dead(host: str) -> None:
    """Record a connect-phase failure for ``host`` and extend its backoff."""
    host = (host or "").lower()
    if not host:
        return
    now = time.monotonic()
    _evict_if_needed(now, host)
    level = _attempts.get(host, 0)
    _attempts[host] = min(level + 1, len(_BACKOFF_SECONDS) - 1)
    # Re-insert so dict order reflects recency for LRU eviction.
    _dead_until.pop(host, None)
    _dead_until[host] = now + _BACKOFF_SECONDS[level]


def mark_alive(host: str) -> None:
    """Clear any dead marking for ``host`` after it responded successfully."""
    host = (host or "").lower()
    _dead_until.pop(host, None)
    _attempts.pop(host, None)
