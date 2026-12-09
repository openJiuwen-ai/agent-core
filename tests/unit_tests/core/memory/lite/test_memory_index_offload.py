# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Regression tests for off-loop memory indexing."""

from __future__ import annotations

import asyncio
import inspect
import sqlite3
import time
from pathlib import Path

import pytest

import openjiuwen.core.memory.lite.manager as manager_mod
from openjiuwen.core.memory.lite.embeddings import EmbeddingAuthError
from openjiuwen.core.memory.lite.internal import build_file_entry
from openjiuwen.core.memory.lite.manager import MemoryIndexManager, MemoryManagerParams
from openjiuwen.core.memory.lite.config import MemorySettings


class _FakeWorkspace:
    def __init__(self, root: Path) -> None:
        self.root_path = str(root)
        self.memory_dir = str(root / "memory")
        Path(self.memory_dir).mkdir(parents=True, exist_ok=True)

    def get_node_path(self, node: str):
        if node == "memory":
            return Path(self.memory_dir)
        if node == "USER.md":
            path = Path(self.root_path) / "USER.md"
            return path if path.exists() else None
        return None

    def get_directory(self, name: str):
        return None


def _settings() -> MemorySettings:
    settings = MemorySettings()
    settings.sources = ["memory"]
    settings.sync = {
        "watch": False,
        "watchDebounceMs": 0,
        "onSearch": False,
        "intervalMinutes": 0,
    }
    settings.store = {
        "path": "memory.db",
        "vector": {"enabled": False},
        "fts": {"enabled": True},
    }
    settings.cache = {"enabled": False}
    return settings


async def _make_manager(tmp_path: Path) -> MemoryIndexManager:
    manager = MemoryIndexManager("test", _FakeWorkspace(tmp_path), _settings())
    await manager.initialize()
    return manager


class _FailingDB:
    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    def execute(self, *args, **kwargs):
        raise self.exc


class _AuthFailProvider:
    id = "fake"
    model = "fake"
    calls = 0

    async def embed_query(self, text: str):
        type(self).calls += 1
        raise EmbeddingAuthError("401")


async def _measure_loop(work) -> tuple[float, int]:
    max_lag = 0.0
    ticks = 0
    finished = False

    async def sampler() -> None:
        nonlocal max_lag, ticks
        last = time.monotonic()
        while not finished:
            await asyncio.sleep(0.01)
            ticks += 1
            now = time.monotonic()
            max_lag = max(max_lag, now - last - 0.01)
            last = now

    sampler_task = asyncio.create_task(sampler())
    try:
        await work
    finally:
        finished = True
        await sampler_task
    return max_lag, ticks


@pytest.mark.asyncio
async def test_index_file_does_not_block_event_loop(tmp_path, monkeypatch) -> None:
    manager = await _make_manager(tmp_path)
    try:
        memory_file = Path(manager.memory_dir) / "note.md"
        memory_file.write_text("# note\n" + "line\n" * 200, encoding="utf-8")
        entry = build_file_entry(str(memory_file), manager.memory_dir)

        def slow_read(_path: str) -> str:
            # 阻塞时长明显大于下面的最大停顿阈值，离环执行才能通过断言。
            time.sleep(1.2)
            return memory_file.read_text(encoding="utf-8")

        monkeypatch.setattr(manager_mod, "_read_text", slow_read)

        max_lag, ticks = await _measure_loop(manager._index_file(entry, "memory"))

        # 阈值留出 CI 调度抖动余量，但仍远小于模拟阻塞时长。
        assert max_lag < 0.5
        assert ticks >= 10
        assert await manager._db(manager._get_file_hash, entry["path"], "memory") == entry["hash"]
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_db_write_runs_off_event_loop(tmp_path, monkeypatch) -> None:
    manager = await _make_manager(tmp_path)
    try:
        memory_file = Path(manager.memory_dir) / "note.md"
        memory_file.write_text("# note\nbody\n", encoding="utf-8")
        entry = build_file_entry(str(memory_file), manager.memory_dir)

        real_write = manager._write_file_index

        def slow_write(*args, **kwargs):
            # 阻塞时长明显大于下面的最大停顿阈值，离环执行才能通过断言。
            time.sleep(1.2)
            return real_write(*args, **kwargs)

        monkeypatch.setattr(manager, "_write_file_index", slow_write)

        max_lag, ticks = await _measure_loop(manager._index_file(entry, "memory"))

        # 阈值留出 CI 调度抖动余量，但仍远小于模拟阻塞时长。
        assert max_lag < 0.5
        assert ticks >= 10
        assert await manager._db(manager._get_file_hash, entry["path"], "memory") == entry["hash"]
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_sync_coalesces_concurrent_triggers(tmp_path, monkeypatch) -> None:
    manager = await _make_manager(tmp_path)
    try:
        calls = 0

        async def fake_sync_once(reason, force) -> None:
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.05)

        monkeypatch.setattr(manager, "_sync_once", fake_sync_once)
        await asyncio.gather(*(manager.sync(reason="watch") for _ in range(8)))
        assert calls <= 2
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_db_lock_does_not_force_full_reindex(tmp_path) -> None:
    manager = await _make_manager(tmp_path)
    real_db = manager.db
    try:
        manager.db = _FailingDB(sqlite3.OperationalError("database is locked"))
        assert await manager._should_full_reindex() is False

        manager.db = _FailingDB(ValueError("boom"))
        assert await manager._should_full_reindex() is True
    finally:
        manager.db = real_db
        await manager.close()


@pytest.mark.asyncio
async def test_embedding_auth_error_opens_circuit(tmp_path) -> None:
    manager = await _make_manager(tmp_path)
    try:
        manager.provider = _AuthFailProvider()
        manager.provider_key = "fake"
        manager.cache_enabled = False
        _AuthFailProvider.calls = 0

        assert await manager._get_embedding("first") is None
        assert await manager._get_embedding("second") is None
        assert _AuthFailProvider.calls == 1
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_full_reindex_rate_limited(tmp_path) -> None:
    manager = await _make_manager(tmp_path)
    try:
        manager._last_full_reindex_at = time.monotonic()
        assert manager._claim_full_reindex() is False

        manager._last_full_reindex_at = None
        assert manager._claim_full_reindex() is True
        assert manager._claim_full_reindex() is False
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_rebuild_detects_removed_embedding_provider(tmp_path) -> None:
    manager = await _make_manager(tmp_path)
    try:
        manager.provider = None
        manager.provider_key = "none:no-embedding"
        await manager._db(manager._write_meta, {
            "provider": "old-provider",
            "model": "old-model",
            "providerKey": "old-key",
            "chunkTokens": 256,
        })
        assert await manager._needs_rebuild_on_config_change() is True
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_search_and_status_after_offloaded_index(tmp_path) -> None:
    manager = await _make_manager(tmp_path)
    try:
        (Path(manager.memory_dir) / "note.md").write_text(
            "alpha beta gamma\n",
            encoding="utf-8",
        )
        manager.dirty = True
        await manager.sync(reason="test")

        if manager.fts_available:
            results = await manager.search("alpha")
            assert any("alpha" in result["snippet"] for result in results)

        status = manager.status()
        assert status["available"] is True
        assert status["files"] >= 1
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_read_failure_is_not_recorded_as_indexed(tmp_path, monkeypatch) -> None:
    manager = await _make_manager(tmp_path)
    try:
        memory_file = Path(manager.memory_dir) / "note.md"
        memory_file.write_text("body\n", encoding="utf-8")
        entry = build_file_entry(str(memory_file), manager.memory_dir)

        async def unavailable(_path: str):
            return None

        monkeypatch.setattr(manager, "_read_memory_file", unavailable)
        await manager._index_file(entry, "memory")

        assert await manager._db(manager._get_file_hash, entry["path"], "memory") is None
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_read_exception_does_not_escape_index_file(tmp_path, monkeypatch) -> None:
    manager = await _make_manager(tmp_path)
    try:
        memory_file = Path(manager.memory_dir) / "note.md"
        memory_file.write_text("body\n", encoding="utf-8")
        entry = build_file_entry(str(memory_file), manager.memory_dir)

        async def boom(_path: str):
            raise OSError("file rotated")

        monkeypatch.setattr(manager, "_read_memory_file", boom)
        await manager._index_file(entry, "memory")

        assert await manager._db(manager._get_file_hash, entry["path"], "memory") is None
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_search_embedding_respects_auth_circuit(tmp_path) -> None:
    manager = await _make_manager(tmp_path)
    try:
        manager.provider = _AuthFailProvider()
        manager.provider_key = "fake"
        manager._embedding_blocked_until = time.monotonic() + 60
        _AuthFailProvider.calls = 0

        assert await manager._embed_query_with_timeout("query") == []
        assert _AuthFailProvider.calls == 0
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_worker_is_released_on_close(tmp_path) -> None:
    manager = await _make_manager(tmp_path)
    key = manager_mod._db_worker_key(manager.db_path)
    try:
        assert key in manager_mod._DB_WORKERS
    finally:
        await manager.close()

    assert key not in manager_mod._DB_WORKERS
    assert key not in manager_mod._DB_WORKER_REFS


def test_cache_key_includes_caller_config(tmp_path) -> None:
    settings_a = _settings()
    settings_a.chunking = {"tokens": 128, "overlap": 16}
    settings_b = _settings()
    settings_b.chunking = {"tokens": 256, "overlap": 32}

    manager_a = MemoryIndexManager("a", _FakeWorkspace(tmp_path), settings_a)
    manager_b = MemoryIndexManager("a", _FakeWorkspace(tmp_path), settings_b)
    assert manager_a._make_cache_key() != manager_b._make_cache_key()


def test_build_file_entry_is_synchronous(tmp_path) -> None:
    path = tmp_path / "a.md"
    path.write_text("hello", encoding="utf-8")

    assert not inspect.iscoroutinefunction(build_file_entry)
    entry = build_file_entry(str(path), str(tmp_path))
    assert entry["path"].endswith("a.md")


class _FixedProvider:
    id = "fake"
    model = "fake"
    calls = 0

    async def embed_query(self, text: str):
        type(self).calls += 1
        return [0.1, 0.2]


@pytest.mark.asyncio
async def test_search_embedding_reuses_index_cache(tmp_path) -> None:
    settings = _settings()
    settings.cache = {"enabled": True}
    manager = MemoryIndexManager("test", _FakeWorkspace(tmp_path), settings)
    await manager.initialize()
    try:
        manager.provider = _FixedProvider()
        manager.provider_key = "fake"
        _FixedProvider.calls = 0

        first = await manager._embed_query_with_timeout("same query")
        second = await manager._embed_query_with_timeout("same query")

        assert first == pytest.approx([0.1, 0.2])
        assert second == pytest.approx([0.1, 0.2])
        assert _FixedProvider.calls == 1
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_initialize_survives_initial_sync_failure(tmp_path, monkeypatch) -> None:
    manager = MemoryIndexManager("test", _FakeWorkspace(tmp_path), _settings())

    async def boom(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(manager, "sync", boom)
    await manager.initialize()
    try:
        assert manager.db is not None
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_cache_hit_warns_when_sys_operation_differs(tmp_path, monkeypatch) -> None:
    warnings = []
    monkeypatch.setattr(
        manager_mod.logger, "warning",
        lambda *args, **kwargs: warnings.append(args),
        raising=False,
    )

    first = await MemoryIndexManager.get(MemoryManagerParams(
        agent_id="a",
        workspace=_FakeWorkspace(tmp_path),
        settings=_settings(),
        sys_operation=object(),
    ))
    second = await MemoryIndexManager.get(MemoryManagerParams(
        agent_id="b",
        workspace=_FakeWorkspace(tmp_path),
        settings=_settings(),
        sys_operation=object(),
    ))
    try:
        assert second is first
        assert any("sys_operation" in str(args) for args in warnings)
    finally:
        await first.close()
