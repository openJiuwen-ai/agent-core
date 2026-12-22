# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""P0 regression: the tiktoken first-use load must stay off the event loop.

The first ``tiktoken.get_encoding`` in a process downloads the BPE vocabulary
through a blocking ``requests.get`` without timeout (~40s on blocked networks).
That load used to run synchronously inside ``ContextEngine.create_context`` on
the event loop, stalling the AgentServer loop long enough for the upper API
keepalive to tear down the WebSocket (frontend: 智能体连接不稳定 OA.05000010).
"""

from __future__ import annotations

import asyncio
import threading
import time

import pytest

import openjiuwen.core.context_engine.token.tiktoken_counter as tiktoken_counter_module
from openjiuwen.core.context_engine import ContextEngine, ContextEngineConfig
from openjiuwen.core.context_engine.token.tiktoken_counter import (
    TiktokenCounter,
    start_background_warm_up,
    warm_up_default_encoding,
)


class _FakeEncoding:
    def encode(self, text, disallowed_special=()):
        return [0] * (len(text) // 4 + 1)


@pytest.fixture(autouse=True)
def _fake_tiktoken(monkeypatch):
    import tiktoken

    monkeypatch.setattr(tiktoken_counter_module, "_warmed_default", None)
    monkeypatch.setattr(tiktoken, "get_encoding", lambda name="cl100k_base": _FakeEncoding())
    # P1 bounded-load contract: the preflight vocab download must stay off
    # the network in tests (empty URL table = no-op) and the negative cache
    # must start clean, so the mocked get_encoding is always reachable and
    # the off-loop assertions below are deterministic on any machine.
    monkeypatch.setattr(tiktoken_counter_module, "_VOCAB_URLS", {})
    monkeypatch.setattr(tiktoken_counter_module, "_vocab_unavailable_until", 0.0)


@pytest.fixture(autouse=True)
def _reset_warm_up_thread():
    tiktoken_counter_module._warm_up_thread = None
    yield
    thread = tiktoken_counter_module._warm_up_thread
    if thread is not None:
        thread.join(timeout=5)
    tiktoken_counter_module._warm_up_thread = None


@pytest.mark.asyncio
async def test_create_context_loads_encoding_off_loop(monkeypatch):
    loop_thread = threading.get_ident()
    seen_threads: list[int] = []

    def spy(name: str = "cl100k_base") -> _FakeEncoding:
        seen_threads.append(threading.get_ident())
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()
        return _FakeEncoding()

    import tiktoken

    monkeypatch.setattr(tiktoken, "get_encoding", spy)

    engine = ContextEngine(ContextEngineConfig(enable_tiktoken_counter=True))
    context = await engine.create_context("ctx-offload-check")

    assert context is not None
    assert seen_threads, "tiktoken encoding was never loaded"
    assert all(tid != loop_thread for tid in seen_threads)


@pytest.mark.asyncio
async def test_background_warm_up_is_single_flight(monkeypatch):
    import tiktoken

    calls: list[str] = []

    def slow_get(name: str = "cl100k_base") -> _FakeEncoding:
        calls.append(name)
        time.sleep(0.2)
        return _FakeEncoding()

    monkeypatch.setattr(tiktoken, "get_encoding", slow_get)

    start_background_warm_up()
    start_background_warm_up()
    start_background_warm_up()

    thread = tiktoken_counter_module._warm_up_thread
    assert thread is not None
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert len(calls) == 1


def test_counter_falls_back_when_encoding_unavailable(monkeypatch):
    import tiktoken

    def boom(name: str = "cl100k_base") -> _FakeEncoding:
        raise RuntimeError("network down")

    monkeypatch.setattr(tiktoken, "get_encoding", boom)

    counter = TiktokenCounter()
    # Develop counter uses the character-based estimate when encoding init fails;
    # keep that contract after reconciling warm-up/lock.
    assert counter.count("hello world") == len("hello world") // 3


def test_warm_up_failure_does_not_raise(monkeypatch):
    import tiktoken

    def boom(name: str = "cl100k_base") -> _FakeEncoding:
        raise RuntimeError("network down")

    monkeypatch.setattr(tiktoken, "get_encoding", boom)

    warm_up_default_encoding()
    assert tiktoken_counter_module.warmed_default_encoding() is None


def test_warmed_vocab_is_not_probed_again_for_new_sessions(monkeypatch):
    probes = []
    monkeypatch.setattr(tiktoken_counter_module, "_ensure_vocab_cached", probes.append)
    warm_up_default_encoding()
    start_background_warm_up()
    assert tiktoken_counter_module._warm_up_thread is None
    first, second = TiktokenCounter(), TiktokenCounter()
    assert first._enc is second._enc and first._enc is not None
    assert first._count_cache is not second._count_cache
    assert probes == ["cl100k_base"]


@pytest.mark.asyncio
async def test_direct_default_load_survives_other_vocab_failure(monkeypatch):
    import tiktoken

    def load(name):
        if name == "o200k_base":
            raise OSError("unavailable")
        return _FakeEncoding()

    monkeypatch.setattr(tiktoken, "get_encoding", load)
    direct = TiktokenCounter()
    assert direct._enc is not None
    assert tiktoken_counter_module.warmed_default_encoding() is direct._enc
    assert TiktokenCounter("gpt-4o").measurement_source == "string_length_fallback"
    assert tiktoken_counter_module._vocab_cooldown_active()

    async def unexpected_worker(*args, **kwargs):
        pytest.fail("default vocabulary was already loaded")

    monkeypatch.setattr(asyncio, "to_thread", unexpected_worker)
    engine = ContextEngine(ContextEngineConfig(enable_tiktoken_counter=True))
    counter = (await engine.create_context("direct")).token_counter()
    assert counter._enc is direct._enc
    assert counter.measurement_source == "tiktoken"
    assert tiktoken_counter_module._warm_up_thread is None
    monkeypatch.setattr(tiktoken, "get_encoding", lambda name: _FakeEncoding())
    assert tiktoken_counter_module.warmed_default_encoding() is None


@pytest.mark.asyncio
async def test_warmed_context_needs_neither_worker_nor_load_lock(monkeypatch):
    warm_up_default_encoding()
    engine = ContextEngine(ContextEngineConfig(enable_tiktoken_counter=True))

    async def unexpected_worker(*args, **kwargs):
        pytest.fail("warm vocabulary should not need the default executor")

    monkeypatch.setattr(asyncio, "to_thread", unexpected_worker)
    monkeypatch.setattr(tiktoken_counter_module, "_ENCODING_LOAD_LOCK", None)
    first = (await engine.create_context("one")).token_counter()
    second = (await engine.create_context("two")).token_counter()
    assert first._enc is second._enc is not None
    assert first._count_cache is not second._count_cache
    assert first.count("hello") == second.count("hello")
    assert first.measurement_source == "tiktoken"
