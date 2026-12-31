# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Guarded processor-lock acquisition on SessionModelContext.

Waiters retain their FIFO position across warnings and propagate cancellation.
Appends during active compression bypass the lock, so FullCompact must discard
a replacement built from a stale message snapshot.
"""
from __future__ import annotations

import asyncio
import functools
import gc
import weakref
from dataclasses import dataclass
from typing import Any, Callable
from unittest.mock import Mock

import pytest
import pytest_asyncio
from pydantic import BaseModel

from openjiuwen.core.context_engine import ContextEngine, ContextEngineConfig, FullCompactProcessorConfig
from openjiuwen.core.context_engine.context import context as context_module
from openjiuwen.core.context_engine.context.context import SessionModelContext
from openjiuwen.core.context_engine.processor.base import ContextProcessor
from openjiuwen.core.foundation.llm import UserMessage
from openjiuwen.core.session.agent import Session


async def _make_context():
    engine = ContextEngine(ContextEngineConfig(default_window_message_num=100))
    return await engine.create_context("lock_guard_ctx", None)


@pytest_asyncio.fixture
async def locked_ctx():
    """Start with a holder and release any remaining lock after the test's tasks settle."""
    ctx = await _make_context()
    lock = ctx._processor_lock
    await lock.acquire()
    try:
        yield ctx
    finally:
        if lock.locked():
            lock.release()


@pytest.fixture
def lock_warnings(monkeypatch: pytest.MonkeyPatch) -> Mock:
    warning = Mock()
    monkeypatch.setattr(context_module.logger, "warning", warning)
    return warning


@dataclass
class _WarningTimer:
    delay: float
    callback: Callable[[], None]
    cancelled: bool = False

    def cancel(self) -> None:
        self.cancelled = True

    def fire(self) -> None:
        assert not self.cancelled
        self.callback()


def _control_timers(monkeypatch: pytest.MonkeyPatch) -> list[_WarningTimer]:
    """Drive the lock watchdog manually, leaving asyncio observation deadlines live."""
    loop = asyncio.get_running_loop()
    call_later = loop.call_later
    timers: list[_WarningTimer] = []

    def schedule(delay, callback, *args, **kwargs):
        if getattr(callback, "__module__", None) != context_module.__name__:
            return call_later(delay, callback, *args, **kwargs)
        bound = functools.partial(callback, *args) if args else callback
        timer = _WarningTimer(delay, bound)
        timers.append(timer)
        return timer

    monkeypatch.setattr(loop, "call_later", schedule)
    return timers


@pytest.mark.asyncio
async def test_guarded_acquire_warns_while_blocked_then_recovers(
    locked_ctx: SessionModelContext,
    monkeypatch: pytest.MonkeyPatch,
    lock_warnings: Mock,
) -> None:
    """Exercise the real event loop timer as well as the manually driven watchdog tests."""
    monkeypatch.setattr(context_module, "_PROCESSOR_LOCK_WARN_INTERVAL_SECONDS", 0.02)
    warned = asyncio.Event()
    lock_warnings.side_effect = lambda *_: warned.set()

    task = asyncio.create_task(locked_ctx._acquire_processor_lock("test_caller"))
    try:
        await _wait_for_event(warned)
        locked_ctx._processor_lock.release()
        await _await_task_settled(task)
        await task
        assert locked_ctx._processor_lock.locked()
        assert "blocked" in lock_warnings.call_args_list[0].args[0]
        assert "acquired" in lock_warnings.call_args.args[0]
    finally:
        await _cleanup_tasks(task)


@pytest.mark.asyncio
async def test_add_messages_and_get_context_window_roundtrip_under_guard() -> None:
    """The guarded lock keeps the normal add/get paths working unchanged."""
    ctx = await _make_context()
    async with asyncio.timeout(5.0):
        await ctx.add_messages(UserMessage(content="hello"))
        window = await ctx.get_context_window(system_messages=[], tools=[])
    contents = [m.content for m in window.get_messages()]
    assert contents == ["hello"]
    assert not ctx._processor_lock.locked()


@pytest.mark.asyncio
async def test_concurrent_add_messages_serialise_without_deadlock() -> None:
    """Concurrent acquirers queue behind each other and all complete."""
    ctx = await _make_context()
    tasks = [asyncio.create_task(ctx.add_messages(UserMessage(content=f"m{i}"))) for i in range(5)]
    try:
        for task in tasks:
            await _await_task_settled(task)
            await task
    finally:
        await _cleanup_tasks(*tasks)
    assert len(ctx.get_messages()) == 5
    assert not ctx._processor_lock.locked()


@pytest.mark.asyncio
async def test_compress_context_busy_path_unaffected(locked_ctx: SessionModelContext) -> None:
    """compress_context still reports busy when the lock is already held."""
    async with asyncio.timeout(5.0):
        assert await locked_ctx.compress_context() == "busy"
    assert locked_ctx._processor_lock.locked()


class _BlockingCompressorConfig(BaseModel):
    pass


class _BlockingLockTestCompressor(ContextProcessor):
    def __init__(self, started: asyncio.Event, release: asyncio.Event) -> None:
        super().__init__(_BlockingCompressorConfig())
        self._started = started
        self._release = release

    async def on_add_messages(self, context, messages_to_add, **kwargs):
        self._started.set()
        await self._release.wait()
        return None, messages_to_add

    def load_state(self, state) -> None:
        return

    def save_state(self) -> dict[str, Any]:
        return {}


def _make_context_with_compressor(
    started: asyncio.Event,
    release: asyncio.Event,
) -> SessionModelContext:
    return SessionModelContext(
        "lock_guard_ctx",
        "lock_guard_session",
        ContextEngineConfig(default_window_message_num=100),
        history_messages=[],
        processors=[_BlockingLockTestCompressor(started, release)],
    )


async def _wait_for_waiters(lock: asyncio.Lock, expected: int = 1, max_ticks: int = 20) -> None:
    for _ in range(max_ticks):
        await asyncio.sleep(0)
        waiters = getattr(lock, "_waiters", None) or ()
        if len(waiters) >= expected:
            return
    waiters = getattr(lock, "_waiters", None) or ()
    assert len(waiters) >= expected


async def _wait_for_event(event: asyncio.Event, max_wait: float = 5.0) -> None:
    async with asyncio.timeout(max_wait):
        await event.wait()


async def _await_task_settled(task: asyncio.Task[Any], max_wait: float = 5.0) -> None:
    done, pending = await asyncio.wait({task}, timeout=max_wait)
    assert task in done
    assert not pending


async def _cleanup_tasks(*tasks: asyncio.Task[Any]) -> None:
    unfinished = {task for task in tasks if not task.done()}
    for task in unfinished:
        task.cancel()
    if unfinished:
        await asyncio.wait(unfinished, timeout=5.0)
    for task in tasks:
        if task.done() and not task.cancelled():
            task.exception()
    assert all(task.done() for task in tasks), "tasks still running after cancellation"


async def _call_lock_entrypoint(ctx: SessionModelContext, entrypoint: str, content: str = "msg") -> None:
    if entrypoint == "add_messages":
        await ctx.add_messages(UserMessage(content=content))
        return
    if entrypoint == "get_context_window":
        await ctx.get_context_window(system_messages=[], tools=[])
        return
    if entrypoint == "compress_context":
        await ctx.compress_context()
        return
    if entrypoint == "processor_guard":
        async with ctx.processor_guard("test_guard"):
            pass
        return
    raise ValueError(f"Unknown entrypoint: {entrypoint}")


@pytest.mark.asyncio
async def test_uncontended_acquire_creates_no_extra_tasks_and_does_not_suspend() -> None:
    """Uncontended acquire creates zero extra tasks and does not force a loop yield (LOCK-01)."""
    ctx = await _make_context()
    loop = asyncio.get_running_loop()
    orig_factory = loop.get_task_factory()
    created = 0

    def counting_factory(ev_loop, coro, **kwargs):
        nonlocal created
        created += 1
        if orig_factory is not None:
            return orig_factory(ev_loop, coro, **kwargs)
        return asyncio.Task(coro, loop=ev_loop, **kwargs)

    loop.set_task_factory(counting_factory)
    try:
        async with asyncio.timeout(5.0):
            ticks: list[str] = []
            loop.call_soon(ticks.append, "ran")
            await ctx._acquire_processor_lock("fast_path")
            assert ticks == []
            assert ctx._processor_lock.locked()
            ctx._processor_lock.release()

            for idx in range(5):
                await ctx.add_messages(UserMessage(content=f"fast-{idx}"))
                await ctx.get_context_window(system_messages=[], tools=[])
                await ctx.compress_context()
                async with ctx.processor_guard("fast_guard"):
                    pass
    finally:
        loop.set_task_factory(orig_factory)

    assert created == 0
    assert not ctx._processor_lock.locked()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "entrypoint",
    ["add_messages", "get_context_window", "compress_context", "processor_guard"],
)
async def test_uncontended_external_cancel_propagates(entrypoint: str) -> None:
    """External cancellation scheduled on the same turn is not swallowed (LOCK-01 / CE-01)."""
    ctx = await _make_context()

    async def run() -> None:
        current = asyncio.current_task()
        assert current is not None
        asyncio.get_running_loop().call_soon(current.cancel)
        await _call_lock_entrypoint(ctx, entrypoint, content="uncontended-cancel")
        await asyncio.sleep(0)

    task = asyncio.create_task(run())
    try:
        await _await_task_settled(task)
        with pytest.raises(asyncio.CancelledError):
            await task
        assert task.cancelled()
        assert task.cancelling() == 1
        assert not ctx._processor_lock.locked()
    finally:
        await _cleanup_tasks(task)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "entrypoint",
    ["add_messages", "get_context_window", "compress_context", "processor_guard"],
)
async def test_uncontended_outer_timeout_propagates(entrypoint: str) -> None:
    """The outer zero deadline expires at the first suspension without corrupting cancelling()."""
    ctx = await _make_context()

    async def run() -> int:
        with pytest.raises(TimeoutError) as raised:
            async with asyncio.timeout(0) as scope:
                await _call_lock_entrypoint(ctx, entrypoint, content="timeout-uncontended")
                await asyncio.sleep(0)
        assert scope.expired()
        assert isinstance(raised.value.__cause__, asyncio.CancelledError)
        current = asyncio.current_task()
        assert current is not None
        return current.cancelling()

    task = asyncio.create_task(run())
    try:
        await _await_task_settled(task)
        assert await task == 0
        assert not ctx._processor_lock.locked()
    finally:
        await _cleanup_tasks(task)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "entrypoint",
    ["add_messages", "get_context_window", "processor_guard"],
)
@pytest.mark.parametrize("deadline_s", [0.0, 0.05])
async def test_contended_outer_timeout_propagates_without_appending(
    locked_ctx: SessionModelContext,
    entrypoint: str,
    deadline_s: float,
) -> None:
    """Blocked acquire under asyncio.timeout(0 / 0.05) raises TimeoutError and does not mutate."""
    lock = locked_ctx._processor_lock

    async def run() -> int:
        with pytest.raises(TimeoutError) as raised:
            async with asyncio.timeout(deadline_s) as scope:
                await _call_lock_entrypoint(locked_ctx, entrypoint, content="must-not-append")
        assert scope.expired()
        assert isinstance(raised.value.__cause__, asyncio.CancelledError)
        current = asyncio.current_task()
        assert current is not None
        return current.cancelling()

    task = asyncio.create_task(run())
    try:
        await _await_task_settled(task)
        assert await task == 0
        assert lock.locked()
        assert not (getattr(lock, "_waiters", None) or ())
        if entrypoint == "add_messages":
            assert locked_ctx.get_messages() == []
    finally:
        await _cleanup_tasks(task)


@pytest.mark.asyncio
@pytest.mark.parametrize("entrypoint", ["add_messages", "get_context_window"])
async def test_contended_same_tick_release_and_cancel_propagates(
    locked_ctx: SessionModelContext,
    entrypoint: str,
) -> None:
    """Releasing the lock and cancelling a queued waiter on the same tick propagates cancel (LOCK-02/03)."""
    lock = locked_ctx._processor_lock

    async def run() -> None:
        await _call_lock_entrypoint(locked_ctx, entrypoint, content="must-not-append")
        await asyncio.sleep(0)

    task = asyncio.create_task(run())
    try:
        await _wait_for_waiters(lock, 1)
        lock.release()
        task.cancel()

        await _await_task_settled(task)
        with pytest.raises(asyncio.CancelledError):
            await task

        assert task.cancelled()
        assert task.cancelling() == 1
        assert not lock.locked()
        assert not (getattr(lock, "_waiters", None) or ())
        if entrypoint == "add_messages":
            assert locked_ctx.get_messages() == []
    finally:
        await _cleanup_tasks(task)


@pytest.mark.asyncio
@pytest.mark.parametrize("entrypoint", ["add_messages", "get_context_window"])
async def test_contended_same_tick_release_and_timeout_propagates(
    locked_ctx: SessionModelContext,
    entrypoint: str,
) -> None:
    """Releasing the lock and expiring an outer timeout on the same tick propagates TimeoutError (LOCK-05)."""
    lock = locked_ctx._processor_lock
    timeout_ref: list[asyncio.Timeout] = []

    async def run() -> int:
        with pytest.raises(TimeoutError) as raised:
            async with asyncio.timeout(10.0) as scope:
                timeout_ref.append(scope)
                await _call_lock_entrypoint(locked_ctx, entrypoint, content="must-not-append")
        assert scope.expired()
        assert isinstance(raised.value.__cause__, asyncio.CancelledError)
        current = asyncio.current_task()
        assert current is not None
        return current.cancelling()

    task = asyncio.create_task(run())
    try:
        await _wait_for_waiters(lock, 1)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 0.005
        loop.call_at(deadline, lock.release)
        timeout_ref[0].reschedule(deadline)

        await _await_task_settled(task)
        assert await task == 0
        assert not lock.locked()
        assert not (getattr(lock, "_waiters", None) or ())
        if entrypoint == "add_messages":
            assert locked_ctx.get_messages() == []
    finally:
        await _cleanup_tasks(task)


@pytest.mark.asyncio
async def test_waiter_cancelled_before_release_preserves_holder_and_stops_timer(
    locked_ctx: SessionModelContext,
    monkeypatch: pytest.MonkeyPatch,
    lock_warnings: Mock,
) -> None:
    """Cancelling a waiter leaves the holder's lock intact and cancels the warning timer (LOCK-04/09)."""
    lock = locked_ctx._processor_lock
    timers = _control_timers(monkeypatch)
    task = asyncio.create_task(locked_ctx.add_messages(UserMessage(content="cancelled-waiter")))
    try:
        await _wait_for_waiters(lock)
        assert len(timers) == 1
        timers[0].fire()
        assert "blocked" in lock_warnings.call_args.args[0]
        task.cancel()
        await _await_task_settled(task)
        with pytest.raises(asyncio.CancelledError):
            await task

        assert lock.locked()
        assert not (getattr(lock, "_waiters", None) or ())
        assert locked_ctx.get_messages() == []
        assert len(timers) == 2 and timers[1].cancelled
        assert lock_warnings.call_count == 1
    finally:
        await _cleanup_tasks(task)


@pytest.mark.asyncio
async def test_external_cancel_on_warning_tick_propagates_and_stops_timer(
    locked_ctx: SessionModelContext,
    monkeypatch: pytest.MonkeyPatch,
    lock_warnings: Mock,
) -> None:
    """External cancellation on the same tick as a warning callback propagates cleanly (LOCK-06)."""
    lock = locked_ctx._processor_lock
    timers = _control_timers(monkeypatch)
    task = asyncio.create_task(locked_ctx.get_context_window(system_messages=[], tools=[]))
    lock_warnings.side_effect = lambda *_: task.cancel()
    try:
        await _wait_for_waiters(lock)
        assert len(timers) == 1
        timers[0].fire()
        await _await_task_settled(task)
        with pytest.raises(asyncio.CancelledError):
            await task

        assert task.cancelling() == 1
        assert lock.locked()
        assert not (getattr(lock, "_waiters", None) or ())
        assert len(timers) == 2 and timers[1].cancelled
        assert lock_warnings.call_count == 1
    finally:
        await _cleanup_tasks(task)


@pytest.mark.asyncio
async def test_repeated_external_cancel_preserves_cancelling_count(locked_ctx: SessionModelContext) -> None:
    """Multiple external cancels on a blocked waiter preserve the exact cancelling count (LOCK-07)."""
    lock = locked_ctx._processor_lock

    task = asyncio.create_task(locked_ctx.get_context_window(system_messages=[], tools=[]))
    try:
        await _wait_for_waiters(lock, 1)
        task.cancel()
        task.cancel()

        await _await_task_settled(task)
        with pytest.raises(asyncio.CancelledError):
            await task

        assert task.cancelling() == 2
        assert lock.locked()
        assert not (getattr(lock, "_waiters", None) or ())
    finally:
        await _cleanup_tasks(task)


@pytest.mark.asyncio
async def test_periodic_warnings_three_intervals_and_recovery_stops_timer(
    locked_ctx: SessionModelContext,
    monkeypatch: pytest.MonkeyPatch,
    lock_warnings: Mock,
) -> None:
    """Exactly three blocked warnings and one recovery carry cumulative waits (LOCK-08/09, I10)."""
    lock = locked_ctx._processor_lock
    timers = _control_timers(monkeypatch)
    caller = "slow_caller"
    waiter = asyncio.create_task(locked_ctx._acquire_processor_lock(caller))
    try:
        await _wait_for_waiters(lock)
        for tick in range(1, 4):
            assert len(timers) == tick
            assert timers[-1].delay == 120.0
            timers[-1].fire()
            assert lock_warnings.call_count == tick
            message, *args = lock_warnings.call_args.args
            assert "blocked" in message
            assert args == [locked_ctx.context_id(), locked_ctx.session_id(), caller, tick * 120.0]

        lock.release()
        await _await_task_settled(waiter)
        await waiter
        assert lock.locked()
        assert lock_warnings.call_count == 4
        message, *args = lock_warnings.call_args.args
        assert "acquired the processor lock" in message
        assert args == [locked_ctx.context_id(), locked_ctx.session_id(), caller, 360.0]
        assert len(timers) == 4 and timers[-1].cancelled
    finally:
        await _cleanup_tasks(waiter)


@pytest.mark.asyncio
async def test_blocked_warning_failure_keeps_next_interval_and_acquisition(
    locked_ctx: SessionModelContext,
    monkeypatch: pytest.MonkeyPatch,
    lock_warnings: Mock,
) -> None:
    """A failed log callback must already have armed the next warning."""
    lock = locked_ctx._processor_lock
    timers = _control_timers(monkeypatch)
    task = asyncio.create_task(locked_ctx._acquire_processor_lock("faulty_logger"))
    try:
        await _wait_for_waiters(lock)
        assert len(timers) == 1
        lock_warnings.side_effect = RuntimeError("blocked log failed")
        with pytest.raises(RuntimeError, match="blocked log failed"):
            timers[0].fire()
        lock_warnings.side_effect = None
        assert len(timers) == 2
        timers[1].fire()
        assert lock_warnings.call_count == 2
        assert "blocked" in lock_warnings.call_args.args[0]
        assert lock_warnings.call_args.args[-1] == 240.0
        lock.release()
        await _await_task_settled(task)
        await task
        assert lock.locked()
        assert "acquired" in lock_warnings.call_args.args[0]
        assert len(timers) == 3 and timers[-1].cancelled
    finally:
        await _cleanup_tasks(task)


@pytest.mark.asyncio
@pytest.mark.parametrize("interval", [0, -1, float("nan"), float("inf")])
async def test_invalid_warning_interval_uses_default(
    monkeypatch: pytest.MonkeyPatch,
    lock_warnings: Mock,
    interval: float,
) -> None:
    ctx = await _make_context()
    timers = _control_timers(monkeypatch)
    monkeypatch.setattr(context_module, "_PROCESSOR_LOCK_WARN_INTERVAL_SECONDS", interval)
    lock_warnings.side_effect = AssertionError("unexpected warning on an idle lock")
    async with asyncio.timeout(5.0):
        async with ctx.processor_guard("idle"):
            assert [timer.delay for timer in timers] == [120.0]
    assert timers[0].cancelled


@pytest.mark.asyncio
async def test_watchdog_releases_captured_caller_without_cyclic_gc() -> None:
    """The self-rescheduling callback must not retain its caller after acquisition."""

    class Caller(str):
        pass

    ctx = await _make_context()
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        async with asyncio.timeout(5.0):
            for _ in range(3):
                caller = Caller("weakref")
                ref = weakref.ref(caller)
                await ctx._acquire_processor_lock(caller)
                ctx._processor_lock.release()
                del caller
                assert ref() is None
    finally:
        if was_enabled:
            gc.enable()


@pytest.mark.asyncio
async def test_fifo_ordering_preserved_across_warning_interval(
    locked_ctx: SessionModelContext,
    monkeypatch: pytest.MonkeyPatch,
    lock_warnings: Mock,
) -> None:
    """Only A crosses an interval while both waiters are queued (LOCK-10)."""
    lock = locked_ctx._processor_lock
    timers = _control_timers(monkeypatch)
    order: list[str] = []

    async def run_waiter(tag: str) -> None:
        async with locked_ctx.processor_guard(tag):
            order.append(tag)

    tasks = [asyncio.create_task(run_waiter("A"))]
    try:
        await _wait_for_waiters(lock)
        original = lock._waiters[0]
        tasks.append(asyncio.create_task(run_waiter("B")))
        await _wait_for_waiters(lock, 2)
        assert len(timers) == 2
        timers[0].fire()
        assert lock._waiters[0] is original and not original.done()
        assert lock_warnings.call_count == 1
        assert "blocked" in lock_warnings.call_args.args[0]
        assert lock_warnings.call_args.args[3] == "A"

        lock.release()
        for task in tasks:
            await _await_task_settled(task)
            await task
        assert order == ["A", "B"]
        assert [call.args[3] for call in lock_warnings.call_args_list] == ["A", "A"]
        assert not lock.locked()
    finally:
        await _cleanup_tasks(*tasks)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc_type", "exc_factory"),
    [
        (RuntimeError, lambda: RuntimeError("recovery log failed")),
        (TimeoutError, lambda: TimeoutError("recovery log timed out")),
        (asyncio.CancelledError, asyncio.CancelledError),
    ],
    ids=["runtime_error", "timeout_error", "cancelled_error"],
)
async def test_recovery_warning_exception_releases_lock(
    locked_ctx: SessionModelContext,
    monkeypatch: pytest.MonkeyPatch,
    lock_warnings: Mock,
    exc_type: type[BaseException],
    exc_factory: Callable[[], BaseException],
) -> None:
    """Exceptions raised by recovery warning logging release the lock cleanly (LOCK-11/12/13, CE-03)."""
    monkeypatch.setattr(context_module, "_PROCESSOR_LOCK_WARN_INTERVAL_SECONDS", 0.015)
    warned = asyncio.Event()

    def faulty_warning(msg, *args) -> None:
        if "blocked" in msg:
            warned.set()
        if "acquired the processor lock" in msg:
            raise exc_factory()

    lock_warnings.side_effect = faulty_warning
    lock = locked_ctx._processor_lock
    task = asyncio.create_task(locked_ctx.add_messages(UserMessage(content="aborted-on-log")))
    try:
        await _wait_for_event(warned)
        lock.release()

        await _await_task_settled(task)
        with pytest.raises(exc_type):
            await task

        assert not lock.locked()
        assert not (getattr(lock, "_waiters", None) or ())
        assert locked_ctx.get_messages() == []

        lock_warnings.side_effect = None
        async with asyncio.timeout(5.0):
            await locked_ctx.add_messages(UserMessage(content="after-log-failure"))
        assert [m.content for m in locked_ctx.get_messages()] == ["after-log-failure"]
        assert not lock.locked()
    finally:
        await _cleanup_tasks(task)


@pytest.mark.asyncio
async def test_compress_context_cancelled_while_waiting_for_lock_cleans_up(locked_ctx: SessionModelContext) -> None:
    """compress_context cancelled while waiting in _acquire_processor_lock leaves state clean (LOCK-14)."""
    lock = locked_ctx._processor_lock
    start = asyncio.Event()
    w1_entered = asyncio.Event()
    w1_release = asyncio.Event()

    async def hold_lock() -> None:
        async with locked_ctx.processor_guard("holder_w1"):
            w1_entered.set()
            await w1_release.wait()

    async def compress_during_handoff() -> None:
        await start.wait()
        assert not lock.locked()
        await locked_ctx.compress_context()

    w1_task = asyncio.create_task(hold_lock())
    compress_task: asyncio.Task[Any] | None = None
    try:
        await _wait_for_waiters(lock, 1)
        compress_task = asyncio.create_task(compress_during_handoff())
        start.set()
        lock.release()

        await _wait_for_event(w1_entered)
        await _wait_for_waiters(lock, 1)
        compress_task.cancel()

        await _await_task_settled(compress_task)
        with pytest.raises(asyncio.CancelledError):
            await compress_task

        assert not locked_ctx._active_compression_in_progress
        assert lock.locked()

        w1_release.set()
        await _await_task_settled(w1_task)
        await w1_task
        assert not locked_ctx._active_compression_in_progress
        assert not lock.locked()
    finally:
        w1_release.set()
        tasks = (w1_task, compress_task) if compress_task is not None else (w1_task,)
        await _cleanup_tasks(*tasks)


@pytest.mark.asyncio
async def test_active_compress_context_busy_and_cancellation_cleanup() -> None:
    """Same-tick second compress_context sees busy, and cancelling the active one cleans up (LOCK-14/15)."""
    started = asyncio.Event()
    release = asyncio.Event()
    ctx = _make_context_with_compressor(started, release)

    first = asyncio.create_task(ctx.compress_context())
    second = asyncio.create_task(ctx.compress_context())
    try:
        await _wait_for_event(started)
        await _await_task_settled(second)
        assert await second == "busy"
        assert ctx._active_compression_in_progress
        assert ctx._processor_lock.locked()

        first.cancel()
        await _await_task_settled(first)
        with pytest.raises(asyncio.CancelledError):
            await first

        assert not ctx._active_compression_in_progress
        assert not ctx._processor_lock.locked()
    finally:
        release.set()
        await _cleanup_tasks(first, second)


@pytest.mark.asyncio
async def test_full_compact_preserves_concurrent_append(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip a stale replacement but allow a later uncontended full compaction (COMPACT-01)."""
    snapshot = asyncio.Event()
    resume = asyncio.Event()

    async def generate_summary(messages, context):
        snapshot.set()
        await resume.wait()
        return "fresh summary"

    engine = ContextEngine(ContextEngineConfig(default_window_message_num=100))
    config = FullCompactProcessorConfig(messages_to_keep=1, session_memory_enabled=False)
    ctx = await engine.create_context(
        "compact",
        Session("compact_session"),
        history_messages=[UserMessage(content="OLD")],
        processors=[("FullCompactProcessor", config)],
    )
    monkeypatch.setattr(ctx._processors[0], "_generate_summary", generate_summary)
    compact = asyncio.create_task(ctx.compress_context(return_state=True))
    try:
        await _wait_for_event(snapshot)
        assert ctx._active_compression_in_progress and ctx._processor_lock.locked()
        async with asyncio.timeout(5.0):
            added = await ctx.add_messages([UserMessage(content="LATE")])
        assert [message.content for message in added] == ["LATE"]
        assert [message.content for message in ctx.get_messages()] == ["OLD", "LATE"]
        resume.set()
        await _await_task_settled(compact)
        result = await compact
        assert result["result"] == "noop"
        assert result["state"]["status"] == "noop"
        assert [message.content for message in ctx.get_messages()] == ["OLD", "LATE"]
        assert not ctx._active_compression_in_progress
        assert not ctx._processor_lock.locked()

        async with asyncio.timeout(5.0):
            assert await ctx.compress_context() == "compressed"
        assert any("fresh summary" in message.content for message in ctx.get_messages())
        assert [message.content for message in ctx.get_messages()].count("LATE") == 1
        assert not ctx._active_compression_in_progress
        assert not ctx._processor_lock.locked()
    finally:
        resume.set()
        await _cleanup_tasks(compact)


@pytest.mark.asyncio
async def test_handoff_waiter_preserves_fifo_and_periodic_warnings(
    locked_ctx: SessionModelContext,
    monkeypatch: pytest.MonkeyPatch,
    lock_warnings: Mock,
) -> None:
    """A waiter arriving during lock handoff keeps FIFO order and periodic warnings (LOCK-16)."""
    lock = locked_ctx._processor_lock
    timers = _control_timers(monkeypatch)
    order: list[str] = []
    start = asyncio.Event()
    w1_entered = asyncio.Event()
    w1_release = asyncio.Event()

    async def run_first() -> None:
        async with locked_ctx.processor_guard("first_waiter"):
            order.append("first")
            w1_entered.set()
            await w1_release.wait()

    async def run_second() -> None:
        await start.wait()
        assert not lock.locked()
        async with locked_ctx.processor_guard("handoff_waiter"):
            order.append("second")

    tasks = [asyncio.create_task(run_first())]
    try:
        await _wait_for_waiters(lock, 1)
        tasks.append(asyncio.create_task(run_second()))
        start.set()
        lock.release()

        await _wait_for_event(w1_entered)
        await _wait_for_waiters(lock)
        assert len(timers) == 2 and timers[0].cancelled
        timers[1].fire()
        assert "blocked" in lock_warnings.call_args.args[0]
        assert lock_warnings.call_args.args[3] == "handoff_waiter"

        w1_release.set()
        for task in tasks:
            await _await_task_settled(task)
            await task

        assert order == ["first", "second"]
        assert not lock.locked()
    finally:
        w1_release.set()
        await _cleanup_tasks(*tasks)


@pytest.mark.asyncio
async def test_cancel_while_holding_lock_in_window_mutator_releases_lock() -> None:
    """A single external cancel terminates a wedged window_mutator and releases the lock (LOCK-17)."""
    entered = asyncio.Event()
    never = asyncio.Event()

    async def wedged_mutator(_context, window):
        entered.set()
        await never.wait()
        return window

    ctx = SessionModelContext(
        "lock_guard_ctx",
        "lock_guard_session",
        ContextEngineConfig(default_window_message_num=100),
        history_messages=[],
        processors=[],
        window_mutators=[wedged_mutator],
    )

    task = asyncio.create_task(ctx.get_context_window(system_messages=[], tools=[]))
    try:
        await _wait_for_event(entered)
        assert ctx._processor_lock.locked()

        task.cancel()
        await _await_task_settled(task)
        with pytest.raises(asyncio.CancelledError):
            await task

        assert not ctx._processor_lock.locked()
        assert not (getattr(ctx._processor_lock, "_waiters", None) or ())
    finally:
        await _cleanup_tasks(task)
