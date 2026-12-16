# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""A stalled auxiliary process must die and later rounds must really reclaim."""

import asyncio
from concurrent.futures import Future
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from filelock import FileLock

from openjiuwen.harness.personal_context import context_capacity as capacity
from openjiuwen.harness.personal_context import context_usage as usage


def _tree(home):
    root = home / "workspace/context"
    root.mkdir(parents=True)
    (root / "description.md").write_text("# Context\n[Old](old.md)\n[Hot](hot.md)\n", encoding="utf-8")
    (root / "old.md").write_text("# Old\n" + "a" * 4000, encoding="utf-8")
    (root / "hot.md").write_text("# Hot\n" + "b" * 3000, encoding="utf-8")
    return root


def test_cleanup_preserves_live_and_unmarked_directories(tmp_path):
    root = _tree(tmp_path)
    state = usage._state_path(tmp_path, "context_usage.json").parent
    abandoned = state / "context-capacity-abandoned"
    active = state / "context-capacity-active"
    unmarked = state / "context-capacity-unmarked"
    unrelated = state / "unrelated"
    for directory in (abandoned, active, unmarked, unrelated):
        directory.mkdir()
        (directory / "keep.md").write_text("candidate data", encoding="utf-8")
    (abandoned / ".owner.lock").touch()
    (unrelated / ".owner.lock").touch()
    with FileLock(active / ".owner.lock", timeout=0):
        capacity._cleanup_capacity_temporary(tmp_path)
        assert active.exists()
    assert not abandoned.exists() and unmarked.exists() and unrelated.exists()
    assert (root / "old.md").exists()


@pytest.mark.asyncio
async def test_cancel_at_request_write_completion_propagates(tmp_path, monkeypatch):
    ready = Future()
    ready.set_result({"ready": True})
    stopped = []
    accepted = []

    def write_completed(_executor, _send):
        completion = asyncio.get_running_loop().create_future()
        caller = asyncio.current_task()

        def complete_and_cancel():
            completion.set_result(None)
            accepted.append(caller.cancel())

        asyncio.get_running_loop().call_soon(complete_and_cancel)
        return completion

    worker = {
        "ready": ready, "busy": False, "closing": False,
        "process": object(), "io": object(),
        "loop": SimpleNamespace(run_in_executor=write_completed),
    }

    async def stop(home, current):
        stopped.append((home, current))

    monkeypatch.setattr(capacity, "_warm_capacity_worker", lambda _: worker)
    monkeypatch.setattr(capacity, "_stop_worker", stop)
    monkeypatch.setattr(capacity.time, "monotonic", lambda: 0.0)
    monkeypatch.setattr(asyncio, "timeout", lambda _: nullcontext())
    task = asyncio.create_task(capacity.run_capacity_maintenance(
        tmp_path, limit_bytes=1, timeout=30, cancelled=lambda: False,
    ))
    with pytest.raises(asyncio.CancelledError):
        await task
    assert accepted == [True]
    assert stopped == [(tmp_path, worker)]
    assert worker["busy"] is False


@pytest.mark.asyncio
async def test_cancel_at_reap_completion_propagates(tmp_path, monkeypatch):
    completion = Future()
    shield = asyncio.shield
    accepted = []

    def shield_and_cancel(awaitable):
        future = shield(awaitable)
        future.add_done_callback(lambda _: accepted.append(task.cancel()))
        return future

    monkeypatch.setattr(capacity, "_reap_worker", lambda *_: completion)
    monkeypatch.setattr(asyncio, "shield", shield_and_cancel)
    task = asyncio.create_task(capacity._stop_worker(tmp_path, {}))
    asyncio.get_running_loop().call_soon(completion.set_result, None)
    with pytest.raises(asyncio.CancelledError):
        await task
    assert accepted == [True]
    assert completion.result() is None
