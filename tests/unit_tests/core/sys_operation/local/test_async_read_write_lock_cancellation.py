# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Cancellation propagation and condition-lock integrity in HybridAsyncReadWriteLock."""

import asyncio
from pathlib import Path

import pytest
from filelock import Timeout as FileLockTimeout

from openjiuwen.core.sys_operation.local._async_read_write_lock import HybridAsyncReadWriteLock

pytestmark = pytest.mark.asyncio


class _NoopFileLock:
    def __init__(self) -> None:
        self.acquire_calls = 0
        self.release_calls = 0

    async def acquire_read(self, **kwargs) -> None:
        del kwargs
        self.acquire_calls += 1

    async def acquire_write(self, **kwargs) -> None:
        del kwargs
        self.acquire_calls += 1

    async def release(self) -> None:
        self.release_calls += 1

    async def close(self) -> None:
        return None

    def evict_singleton(self) -> None:
        return None


def _make_lock(tmp_path: Path) -> tuple[HybridAsyncReadWriteLock, _NoopFileLock]:
    lock = HybridAsyncReadWriteLock(tmp_path / "rw.lock", is_singleton=False)
    backend = _NoopFileLock()
    lock._file = backend
    return lock, backend


async def _await_task(task: asyncio.Task) -> None:
    done, _ = await asyncio.wait({task}, timeout=5)
    if task not in done:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        pytest.fail("Lock task did not settle")
    await task


@pytest.mark.parametrize("mode", ["read", "write"])
async def test_uncontended_condition_wait_does_not_swallow_queued_cancel(tmp_path: Path, mode: str) -> None:
    lock, _ = _make_lock(tmp_path)
    completed_body = False

    async def run() -> None:
        nonlocal completed_body
        loop = asyncio.get_running_loop()
        loop.call_soon(asyncio.current_task().cancel)
        cm = lock.read(timeout=5.0) if mode == "read" else lock.write(timeout=5.0)
        async with cm:
            await asyncio.sleep(0)
            completed_body = True

    task = asyncio.create_task(run())
    try:
        with pytest.raises(asyncio.CancelledError):
            await _await_task(task)
        assert task.cancelled()
        assert not completed_body
        assert lock._readers == 0
        assert not lock._writer
        assert not lock._condition.locked()
    finally:
        await lock.close()


@pytest.mark.parametrize("mode", ["read", "write"])
async def test_uncontended_condition_wait_does_not_swallow_outer_timeout(tmp_path: Path, mode: str) -> None:
    lock, _ = _make_lock(tmp_path)
    completed_body = False
    outer = asyncio.timeout(None)

    async def run() -> None:
        nonlocal completed_body
        loop = asyncio.get_running_loop()
        cm = lock.read(timeout=5.0) if mode == "read" else lock.write(timeout=5.0)
        async with outer:
            outer.reschedule(loop.time())
            async with cm:
                await asyncio.sleep(0)
                completed_body = True

    task = asyncio.create_task(run())
    try:
        with pytest.raises(TimeoutError):
            await _await_task(task)
        assert outer.expired()
        assert not completed_body
        assert lock._readers == 0
        assert not lock._writer
        assert not lock._condition.locked()
    finally:
        await lock.close()


@pytest.mark.parametrize("mode", ["read", "write"])
async def test_contended_condition_wakeup_race_propagates_cancel(tmp_path: Path, mode: str) -> None:
    lock, backend = _make_lock(tmp_path)
    entered = False

    if mode == "read":
        lock._writer = True
    else:
        lock._readers = 1

    async def waiter() -> None:
        nonlocal entered
        cm = lock.read(timeout=5.0) if mode == "read" else lock.write(timeout=5.0)
        async with cm:
            entered = True

    task = asyncio.create_task(waiter())
    try:
        for _ in range(10):
            await asyncio.sleep(0)
            if lock._condition._waiters:
                break
        assert lock._condition._waiters

        async with lock._condition:
            lock._writer = False
            lock._readers = 0
            lock._condition.notify_all()
            task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await _await_task(task)
        assert task.cancelled()
        assert not entered
        assert backend.acquire_calls == 0
        assert lock._writers_waiting == 0
        assert not lock._condition.locked()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        lock._writer = False
        lock._readers = 0
        await lock.close()


@pytest.mark.parametrize("mode", ["read", "write"])
async def test_double_cancel_during_condition_reacquire_never_releases_peer_lock(tmp_path: Path, mode: str) -> None:
    lock, _ = _make_lock(tmp_path)
    peer_entered = asyncio.Event()
    peer_release = asyncio.Event()

    if mode == "read":
        lock._writer = True
    else:
        lock._readers = 1

    async def waiter() -> None:
        cm = lock.read(timeout=5.0) if mode == "read" else lock.write(timeout=5.0)
        async with cm:
            pytest.fail("Waiter should not enter protected section after cancellation")

    async def peer_holder() -> None:
        async with lock._condition:
            peer_entered.set()
            await peer_release.wait()
            assert lock._condition.locked()

    waiter_task = asyncio.create_task(waiter())
    peer_task = None
    try:
        for _ in range(10):
            await asyncio.sleep(0)
            if lock._condition._waiters:
                break
        assert lock._condition._waiters

        peer_task = asyncio.create_task(peer_holder())
        await peer_entered.wait()
        assert lock._condition.locked()

        # First cancel enters Condition.wait()'s re-acquire loop; second cancel hits re-acquire.
        waiter_task.cancel()
        await asyncio.sleep(0)
        waiter_task.cancel()
        await asyncio.sleep(0)

        assert lock._condition.locked()
        assert not waiter_task.done()

        peer_release.set()
        await _await_task(peer_task)

        with pytest.raises(asyncio.CancelledError):
            await _await_task(waiter_task)
        assert waiter_task.cancelled()
        assert not lock._condition.locked()
        assert lock._writers_waiting == 0
    finally:
        peer_release.set()
        for t in (waiter_task, peer_task):
            if t is not None and not t.done():
                t.cancel()
                await asyncio.gather(t, return_exceptions=True)
        lock._writer = False
        lock._readers = 0
        await lock.close()


@pytest.mark.parametrize("mode", ["read", "write"])
async def test_condition_wait_deadline_raises_file_lock_timeout(tmp_path: Path, mode: str) -> None:
    lock, _ = _make_lock(tmp_path)
    if mode == "read":
        lock._writer = True
    else:
        lock._readers = 1

    try:
        cm_zero = lock.read(timeout=0) if mode == "read" else lock.write(timeout=0)
        with pytest.raises(FileLockTimeout):
            async with cm_zero:
                pass

        cm_short = lock.read(timeout=0.01) if mode == "read" else lock.write(timeout=0.01)
        with pytest.raises(FileLockTimeout):
            async with cm_short:
                pass

        assert lock._writers_waiting == 0
        assert not lock._condition.locked()
    finally:
        lock._writer = False
        lock._readers = 0
        await lock.close()
