# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Cancellation competing with the last await of a context processor hook."""

import asyncio

import pytest

from openjiuwen.core.context_engine import (
    CancellationCause,
    ContextEngineConfig,
    ContextProcessor,
    clear_cancellation_cause,
    mark_cancellation_cause,
)
from openjiuwen.core.context_engine.context.compression_scope import (
    context_compression_operation,
    current_context_compression_operation_id,
)
from openjiuwen.core.context_engine.context.context import SessionModelContext
from openjiuwen.core.foundation.llm import UserMessage

pytestmark = pytest.mark.asyncio
_SITES = ("passive_get", "passive_add", "active_get", "active_add")


class _BlockingCompressor(ContextProcessor):
    def __init__(self, config):
        super().__init__(config)
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.operation_id = ""

    async def _process(self, value):
        self.operation_id = current_context_compression_operation_id()
        self.entered.set()
        await self.release.wait()
        return None, value

    def load_state(self, state):
        return None

    def save_state(self):
        return {}


class _AddCompressor(_BlockingCompressor):
    async def trigger_add_messages(self, context, messages_to_add, **kwargs):
        return True

    async def on_add_messages(self, context, messages_to_add, **kwargs):
        return await self._process(messages_to_add)


class _GetCompressor(_BlockingCompressor):
    async def trigger_get_context_window(self, context, context_window, **kwargs):
        return True

    async def on_get_context_window(self, context, context_window, **kwargs):
        return await self._process(context_window)


def _make_context(site, timeout):
    config = ContextEngineConfig(compression_timeout=timeout)
    processor = _GetCompressor(config) if site.endswith("_get") else _AddCompressor(config)
    context = SessionModelContext(
        "hook-test",
        f"hook-test-{site}",
        config,
        processors=[processor],
        history_messages=[UserMessage(content="existing")],
    )
    return context, processor


async def _invoke(context, site):
    with context_compression_operation("caller"):
        try:
            if site == "passive_get":
                await context.get_context_window()
            elif site == "passive_add":
                await context.add_messages(UserMessage(content="incoming"))
            else:
                await context.compress_context()
        finally:
            assert current_context_compression_operation_id() == "caller"


def _assert_states(context, processor, status, reason):
    started, terminal = context._processor_state_recorder.history()
    assert started["status"] == "started"
    assert processor.operation_id
    assert processor.operation_id == started["operation_id"] == terminal["operation_id"]
    assert (terminal["status"], terminal["reason"]) == (status, reason)


async def _await_task(task):
    done, _ = await asyncio.wait({task}, timeout=5)
    if task not in done:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        pytest.fail("Processor task did not finish")
    await task


async def _race_completion(processor, task, outer=None):
    try:
        async with asyncio.timeout(5):
            await processor.entered.wait()
        # Queue cancellation and hook resumption in the same loop turn. With
        # wait_for on 3.11 the child finishes before the parent handles cancellation.
        loop = asyncio.get_running_loop()
        if outer is None:
            loop.call_soon(task.cancel)
        else:
            outer.reschedule(loop.time())
        processor.release.set()
        await _await_task(task)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("site", _SITES)
@pytest.mark.parametrize(
    "compression_timeout, cause, status, reason",
    [
        (60, None, "failed", "processor_cancelled"),
        (60, CancellationCause.PAUSE, "paused", "user_pause"),
        (60, CancellationCause.CANCEL, "cancelled", "user_cancel"),
        (None, None, "failed", "processor_cancelled"),
    ],
)
async def test_external_cancel_at_hook_completion(site, compression_timeout, cause, status, reason):
    context, processor = _make_context(site, compression_timeout)
    if cause is not None:
        mark_cancellation_cause(context.session_id(), cause)
    try:
        task = asyncio.create_task(_invoke(context, site))
        with pytest.raises(asyncio.CancelledError):
            await _race_completion(processor, task)
        assert task.cancelled()
        _assert_states(context, processor, status, reason)
    finally:
        clear_cancellation_cause(context.session_id())


@pytest.mark.parametrize("site", _SITES)
async def test_outer_timeout_at_hook_completion(site):
    context, processor = _make_context(site, 60)
    outer = asyncio.timeout(None)

    async def run_with_timeout():
        async with outer:
            await _invoke(context, site)

    task = asyncio.create_task(run_with_timeout())
    with pytest.raises(TimeoutError):
        await _race_completion(processor, task, outer)
    assert outer.expired()
    _assert_states(context, processor, "failed", "processor_cancelled")


@pytest.mark.parametrize("site", _SITES)
async def test_hook_timeout_records_processor_error(site):
    context, processor = _make_context(site, 0.01)
    await _await_task(asyncio.create_task(_invoke(context, site)))
    _assert_states(context, processor, "failed", "processor_error")


@pytest.mark.parametrize("site", ("active_get", "active_add"))
async def test_draft_hook_timeout_propagates(site):
    context, processor = _make_context(site, 0.01)
    context._compaction_draft = True
    with pytest.raises(TimeoutError):
        await _await_task(asyncio.create_task(_invoke(context, site)))
    assert processor.entered.is_set()
    assert context._processor_state_recorder.history() == []


@pytest.mark.parametrize("site", _SITES)
async def test_disabled_hook_timeout_allows_completion(site):
    context, processor = _make_context(site, None)
    processor.release.set()
    await _invoke(context, site)
    _assert_states(context, processor, "noop", "processor_noop")
