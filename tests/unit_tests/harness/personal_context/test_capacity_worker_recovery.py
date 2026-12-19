# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""A stalled auxiliary process must die and later rounds must really reclaim."""

import asyncio
from concurrent.futures import Future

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


