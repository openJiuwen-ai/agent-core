# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Concurrent first MemoryIndexManager.get() calls must not race into duplicate initialization.

Two coroutines asking for the same cache_key used to each miss INDEX_CACHE,
each construct a manager and each run initialize() (same memory.db, duplicate
watchdog observer and timers); the later cache write orphaned the first
instance, which kept holding resources forever.
"""

import asyncio
from types import SimpleNamespace

import pytest

from openjiuwen.core.memory.lite import manager as lite_manager
from openjiuwen.core.memory.lite.manager import MemoryIndexManager, MemoryManagerParams


def _params(agent_id: str = "agent-1") -> MemoryManagerParams:
    """Minimal params: get_node_path returning None keeps every path empty."""
    return MemoryManagerParams(
        agent_id=agent_id,
        workspace=SimpleNamespace(get_node_path=lambda name: None),
    )


@pytest.fixture
def reset_caches(monkeypatch):
    cache: dict = {}
    locks: dict = {}
    monkeypatch.setattr(lite_manager, "INDEX_CACHE", cache)
    monkeypatch.setattr(lite_manager, "_MANAGER_GET_LOCKS", locks, raising=False)
    return cache, locks


@pytest.fixture
def counting_initialize(monkeypatch):
    """Replace initialize() with a yielding stub so the race window is deterministic."""
    calls: list = []

    async def _stub_initialize(self) -> None:
        calls.append(self)
        await asyncio.sleep(0.01)

    monkeypatch.setattr(MemoryIndexManager, "initialize", _stub_initialize)
    return calls


@pytest.mark.asyncio
async def test_concurrent_first_get_returns_the_same_instance(reset_caches, counting_initialize):
    cache, _ = reset_caches
    params = _params()

    first, second = await asyncio.gather(MemoryIndexManager.get(params), MemoryIndexManager.get(params))

    assert first is second, "concurrent first get() built two manager instances"
    assert len(cache) == 1
    assert len(counting_initialize) == 1, "initialize() ran once per concurrent get() pair"


@pytest.mark.asyncio
async def test_get_reuses_the_cached_manager_on_subsequent_calls(reset_caches, counting_initialize):
    cache, _ = reset_caches
    params = _params()

    first = await MemoryIndexManager.get(params)
    second = await MemoryIndexManager.get(params)

    assert first is second
    assert len(cache) == 1
    assert len(counting_initialize) == 1
