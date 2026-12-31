# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Concurrent appends must survive stale snapshots taken by active compression."""

import asyncio
from contextlib import asynccontextmanager

import pytest

from openjiuwen.core.context_engine import ContextEngineConfig, FullCompactProcessor, FullCompactProcessorConfig
from openjiuwen.core.context_engine.context.context import SessionModelContext
from openjiuwen.core.context_engine.context.context_utils import ContextUtils
from openjiuwen.core.context_engine.processor.base import ContextEvent, ContextProcessor
from openjiuwen.core.foundation.llm import AssistantMessage, UsageMetadata, UserMessage
from openjiuwen.core.session.agent import Session

pytestmark = pytest.mark.asyncio


def _context(*processors, history=None, limit=None, session=None):
    return SessionModelContext(
        "ctx",
        "session",
        ContextEngineConfig(max_context_message_num=limit),
        history_messages=history if history is not None else [UserMessage(content="original")],
        processors=list(processors),
        session_ref=session,
    )


def _contents(messages):
    return [message.content for message in messages]


class _Pause:
    def __init__(self):
        self.entered = asyncio.Event()
        self.resume = asyncio.Event()

    async def wait(self):
        self.entered.set()
        await self.resume.wait()


@asynccontextmanager
async def _compressing(context, pause):
    task = asyncio.create_task(context.compress_context(return_state=True))
    try:
        async with asyncio.timeout(5):
            await pause.entered.wait()
            yield task
            pause.resume.set()
            if not task.cancelled():
                await task
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


class _WindowOffloader(ContextProcessor):
    def __init__(self, *, write_inside=False):
        super().__init__(ContextEngineConfig())
        self.pause = _Pause()
        self.write_inside = write_inside
        self.window = None

    async def trigger_get_context_window(self, context, context_window, **kwargs):
        return True

    async def on_get_context_window(self, context, context_window, **kwargs):
        self.window = context_window
        await self.pause.wait()
        context_window.context_messages = [UserMessage(content="offloaded")]
        if self.write_inside:
            # Built-in window processors can write once here and again via the returned window.
            context.set_messages(context_window.context_messages)
        return ContextEvent(event_type=self.processor_type()), context_window


class _AddCompressor(ContextProcessor):
    def __init__(self, *, with_history=True, reread=False):
        super().__init__(ContextEngineConfig())
        self.pause = _Pause()
        self.with_history = with_history
        self.reread = reread
        self.seen = []

    async def on_add_messages(self, context, messages_to_add, **kwargs):
        self.seen = context.get_messages(with_history=self.with_history)
        await self.pause.wait()
        source = context.get_messages() if self.reread else self.seen
        tail = [message.model_copy(deep=True) for message in source[1:]]
        context.set_messages([UserMessage(content="compacted"), *tail], with_history=self.with_history)
        return ContextEvent(event_type=self.processor_type()), []


@pytest.mark.parametrize("batches", [[["late"]], [["a", "b"], ["c"], ["d", "e"]]])
async def test_full_compact_preserves_bypass_appends_in_order(monkeypatch, batches):
    pause = _Pause()
    processor = FullCompactProcessor(FullCompactProcessorConfig(messages_to_keep=0, session_memory_enabled=False))

    async def generate_summary(messages, context):
        await pause.wait()
        return "generated summary"

    monkeypatch.setattr(processor, "_generate_summary", generate_summary)
    history = [UserMessage(content="old"), AssistantMessage(content="answer")]
    context = _context(processor, history=history, session=Session(session_id="session"))
    late = []
    async with _compressing(context, pause) as task:
        for batch in batches:
            messages = [UserMessage(content=text) for text in batch]
            assert await context.add_messages(messages) == messages
            late.extend(messages)
        assert context.get_messages()[2:] == late

    assert task.result()["result"] == "compressed"
    messages = context.get_messages()
    assert messages[0].content.startswith(processor.config.marker)
    assert "generated summary" in messages[1].content
    assert messages[-len(late):] == late
    assert all(messages.count(message) == 1 for message in late)
    assert task.result()["state"]["after"]["messages"] == len(messages)


@pytest.mark.parametrize("write_inside,limit", [(False, 3), (True, 3), (False, 2)])
async def test_window_writeback_and_state_include_retained_tail(write_inside, limit):
    processor = _WindowOffloader(write_inside=write_inside)
    context = _context(processor, limit=limit)
    async with _compressing(context, processor.pause) as task:
        await context.add_messages([UserMessage(content="a"), UserMessage(content="b")])

    assert task.result()["result"] == "compressed"
    assert _contents(context.get_messages()) == ["offloaded", "a", "b"][-limit:]
    assert processor.window.context_messages == context.get_messages()
    state = task.result()["state"]
    assert state["after"]["messages"] == state["statistic"]["total_messages"] == limit


async def test_offload_then_compact_sees_each_append_once():
    first = _WindowOffloader(write_inside=True)
    second = _AddCompressor()
    context = _context(second, first)
    async with _compressing(context, first.pause) as task:
        await context.add_messages(UserMessage(content="late1"))
        first.pause.resume.set()
        await second.pause.entered.wait()
        await context.add_messages(UserMessage(content="late2"))
        second.pause.resume.set()

    assert task.result()["result"] == "compressed"
    assert _contents(second.seen) == ["offloaded", "late1"]
    assert _contents(context.get_messages()) == ["compacted", "late1", "late2"]


async def test_second_processor_can_compact_message_appended_during_first_processor():
    class _DroppingCompactor(ContextProcessor):
        def __init__(self):
            super().__init__(ContextEngineConfig())
            self.pause = _Pause()
            self.seen = []

        async def on_add_messages(self, context, messages_to_add, **kwargs):
            self.seen = context.get_messages()
            await self.pause.wait()
            context.set_messages([UserMessage(content="summarized_all")])
            return ContextEvent(event_type=self.processor_type()), []

    first = _WindowOffloader(write_inside=True)
    second = _DroppingCompactor()
    context = _context(second, first)
    async with _compressing(context, first.pause) as task:
        await context.add_messages(UserMessage(content="late1"))
        first.pause.resume.set()
        await second.pause.entered.wait()
        second.pause.resume.set()

    assert task.result()["result"] == "compressed"
    assert _contents(second.seen) == ["offloaded", "late1"]
    assert _contents(context.get_messages()) == ["summarized_all"]


async def test_reread_preserves_processor_copy_without_duplicating_message_id():
    processor = _AddCompressor(reread=True)
    context = _context(processor)
    late = UserMessage(content="late")
    async with _compressing(context, processor.pause):
        await context.add_messages(late)

    assert _contents(context.get_messages()) == ["compacted", "late"]
    assert context.get_messages()[-1] == late
    assert context.get_messages()[-1] is not late


async def test_repeated_append_of_same_object_preserves_both_arrivals():
    processor = _WindowOffloader(write_inside=True)
    context = _context(processor)
    late = UserMessage(content="late")
    async with _compressing(context, processor.pause):
        await context.add_messages(late)
        await context.add_messages(late)

    assert _contents(context.get_messages()) == ["offloaded", "late", "late"]


@pytest.mark.parametrize("mutation", ["clear", "pop", "replace"])
async def test_external_mutation_wins_over_stale_writeback(mutation):
    processor = _WindowOffloader(write_inside=True)
    context = _context(processor)
    async with _compressing(context, processor.pause) as task:
        await context.add_messages([UserMessage(content="keep"), UserMessage(content="remove")])
        if mutation == "clear":
            await context.clear_messages()
            expected = []
        elif mutation == "pop":
            assert _contents(context.pop_messages()) == ["remove"]
            expected = ["original", "keep"]
        else:
            context.set_messages([UserMessage(content="external")])
            expected = ["external"]
        await context.add_messages(UserMessage(content="later"))

    assert task.result()["result"] == "noop"
    assert _contents(context.get_messages()) == [*expected, "later"]
    assert processor.window.context_messages == context.get_messages()


@pytest.mark.parametrize("limit", [None, 2])
async def test_history_and_usage_follow_retained_prefix_and_replacement(limit):
    previous = AssistantMessage(content="answer", usage_metadata=UsageMetadata(total_tokens=10))
    history = [UserMessage(content="old"), previous]
    processor = _AddCompressor(with_history=False)
    context = _context(processor, history=history, limit=limit)
    late = AssistantMessage(content="late", usage_metadata=UsageMetadata(total_tokens=20))
    async with _compressing(context, processor.pause) as task:
        await context.add_messages(late)
        assert ContextUtils.has_valid_usage_metadata(previous) is (limit is None)

    retained = context.get_messages()
    assert retained[-1] is late
    assert not ContextUtils.has_valid_usage_metadata(late)
    assert task.result()["state"]["after"]["messages"] == len(retained)
    assert _contents(context.get_messages(with_history=False)) == ["compacted", "late"]
    assert retained[:-2] == (history if limit is None else [])
    assert context.message_revision() == 2


@pytest.mark.parametrize("outcome", ["cancel", "error", "noop"])
async def test_interrupted_or_noop_compression_keeps_append_and_resets_tracking(monkeypatch, outcome):
    processor = _WindowOffloader()
    context = _context(processor)

    async def interrupt(ctx, window, **kwargs):
        await processor.pause.wait()
        if outcome == "error":
            raise RuntimeError("offload failed")
        return None, window

    with monkeypatch.context() as patch:
        patch.setattr(processor, "on_get_context_window", interrupt)
        async with _compressing(context, processor.pause) as task:
            await context.add_messages(UserMessage(content="late"))
            if outcome == "cancel":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        if outcome != "cancel":
            assert task.result()["result"] == "noop"

    assert _contents(context.get_messages()) == ["original", "late"]
    state = context._processor_state_recorder.history()[-1]
    assert state["status"] == ("noop" if outcome == "noop" else "failed")
    assert state["after"]["messages"] == 2
    assert await context.compress_context() == "compressed"
    assert _contents(context.get_messages()) == ["offloaded"]


async def test_same_tick_compression_is_busy_before_first_releases_lock():
    processor = _AddCompressor()
    context = _context(processor)
    first = asyncio.create_task(context.compress_context())
    second = asyncio.create_task(context.compress_context(return_state=True))
    try:
        async with asyncio.timeout(5):
            await processor.pause.entered.wait()
            result = await second
            assert result["result"] == result["state"]["reason"] == "busy"
            assert not first.done()
    finally:
        processor.pause.resume.set()
        await asyncio.gather(first, second, return_exceptions=True)
    assert first.result() == "compressed"


async def test_cancellation_before_acquire_does_not_release_another_holder_or_leak_reservation(monkeypatch):
    context = _context()
    pause = _Pause()

    async def delayed_acquire(caller):
        await pause.wait()

    with monkeypatch.context() as patch:
        patch.setattr(context, "_acquire_processor_lock", delayed_acquire)
        async with _compressing(context, pause) as task:
            assert not context._processor_lock.locked()
            assert await context.compress_context() == "busy"
            async with context._processor_lock:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert context._processor_lock.locked()

    assert await context.compress_context() == "noop"
