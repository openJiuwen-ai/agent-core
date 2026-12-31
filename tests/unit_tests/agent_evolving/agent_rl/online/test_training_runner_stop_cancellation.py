# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Cancellation propagation during TrainingRunner.stop() lock acquisition."""

import asyncio

import pytest

from openjiuwen.agent_evolving.agent_rl.online import training_runner as runner_mod
from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import BaseError

pytestmark = pytest.mark.asyncio


class _SpyStore:
    def __init__(self, record=None) -> None:
        self.record = record
        self.get_calls = 0

    async def get(self, training_run_id: str):
        del training_run_id
        self.get_calls += 1
        await asyncio.sleep(0)
        return self.record


def _make_runner(store: _SpyStore) -> runner_mod.TrainingRunner:
    runner = runner_mod.TrainingRunner.__new__(runner_mod.TrainingRunner)
    runner._lock = asyncio.Lock()
    runner._stop_requests = set()
    runner._tasks = {}
    runner._stop_tasks = {}
    runner._run_store = store
    runner._ppo = None
    return runner


async def _await_task(task: asyncio.Task) -> None:
    done, _ = await asyncio.wait({task}, timeout=5)
    if task not in done:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        pytest.fail("stop() task did not settle")
    await task


def _terminal_record(training_run_id: str) -> runner_mod.TrainingRunRecord:
    return runner_mod.TrainingRunRecord(
        training_run_id=training_run_id,
        status=runner_mod.RunStatus.SUCCEEDED,
        stage=runner_mod.RunStage.ACTIVATING,
        sample_count=0,
        policy_versions={},
        created_at="2026-12-31T00:00:00Z",
    )


async def test_stop_does_not_swallow_queued_external_cancel_when_lock_free() -> None:
    store = _SpyStore(record=_terminal_record("run-1"))
    runner = _make_runner(store)

    async def run() -> None:
        loop = asyncio.get_running_loop()
        loop.call_soon(asyncio.current_task().cancel)
        await runner.stop("run-1")

    task = asyncio.create_task(run())
    with pytest.raises(asyncio.CancelledError):
        await _await_task(task)

    assert task.cancelled()
    assert not runner._lock.locked()


async def test_stop_propagates_cancel_on_lock_wakeup_race() -> None:
    store = _SpyStore()
    runner = _make_runner(store)
    await runner._lock.acquire()

    task = asyncio.create_task(runner.stop("run-2"))
    try:
        for _ in range(10):
            await asyncio.sleep(0)
            if runner._lock._waiters:
                break
        assert runner._lock._waiters

        # Release lock and cancel waiter in the same event-loop turn.
        runner._lock.release()
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await _await_task(task)

        assert task.cancelled()
        assert store.get_calls == 0
        assert not runner._lock.locked()
    finally:
        if runner._lock.locked():
            runner._lock.release()


async def test_stop_does_not_swallow_outer_timeout_when_lock_free() -> None:
    store = _SpyStore(record=_terminal_record("run-3"))
    runner = _make_runner(store)
    outer = asyncio.timeout(None)

    async def run() -> None:
        loop = asyncio.get_running_loop()
        async with outer:
            outer.reschedule(loop.time())
            await runner.stop("run-3")

    task = asyncio.create_task(run())
    with pytest.raises(TimeoutError):
        await _await_task(task)

    assert outer.expired()
    assert not runner._lock.locked()


async def test_stop_timeout_returns_current_or_raises_not_found(monkeypatch) -> None:
    runner = _make_runner(_SpyStore(record=None))
    monkeypatch.setattr(runner_mod, "STOP_WAIT_SECONDS", 0.01)

    await runner._lock.acquire()
    try:
        with pytest.raises(BaseError) as exc_info:
            await runner.stop("missing-run")
        assert exc_info.value.code == StatusCode.AGENT_RL_TRAINING_RUN_NOT_FOUND.code
        assert isinstance(exc_info.value.__cause__, TimeoutError)
        assert runner._lock.locked()

        sentinel = object()
        runner._run_store = _SpyStore(record=sentinel)
        assert await runner.stop("active-run") is sentinel
        assert runner._lock.locked()
    finally:
        runner._lock.release()
