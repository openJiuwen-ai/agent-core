# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""External memory operation ownership and lifetime."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from openjiuwen.core.memory.external.recorder import NoopRecorder
from openjiuwen.extensions.observability.request_context import RequestSnapshot, current_request, use_request
from openjiuwen.extensions.observability.semconv import (
    GEN_AI_TOOL_CALL_ID,
    GEN_AI_TOOL_NAME,
    OJ_AGENT_MODE,
    OJ_REQUEST_ID,
    OJ_SESSION_ID,
)
from openjiuwen.extensions.observability.span_context import ActiveSpanTracker
from openjiuwen.harness.rails.memory import observability
from openjiuwen.harness.rails.memory.external_memory_rail import ExternalMemoryRail, drain_external_memory
from tests.unit_tests.harness.rails.test_external_memory_prefetch import make_context
from tests.unit_tests.harness.rails.test_external_memory_rail import MockMemoryProvider

pytestmark = pytest.mark.asyncio


@pytest.fixture
def traces(monkeypatch):
    tp = TracerProvider()
    tracker = ActiveSpanTracker()
    exporter = InMemorySpanExporter()
    tp.add_span_processor(tracker)
    tp.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(observability, "get_tracer", tp.get_tracer)
    tracer = tp.get_tracer("test")
    root = tracer.start_span("root", attributes={OJ_SESSION_ID: "same", OJ_REQUEST_ID: "A", OJ_AGENT_MODE: "test"})
    with use_request(RequestSnapshot.from_root(root)):
        yield root, exporter, tracker, tracer
    if root.is_recording():
        root.end()
    tp.shutdown()


def _spans(exporter, name):
    return [span for span in exporter.get_finished_spans() if span.name == name]


@pytest.mark.parametrize("opt_in", [False, True])
async def test_init_is_backward_compatible_and_once_per_provider(opt_in):
    plugin = MockMemoryProvider()
    plugin.initialize = AsyncMock()
    plugin.supports_memory_observability = opt_in
    rail = ExternalMemoryRail(plugin)
    await rail.before_invoke(make_context())
    await rail.before_invoke(make_context())
    plugin.initialize.assert_awaited_once()
    params = plugin.initialize.await_args.kwargs
    if opt_in:
        assert isinstance(params.pop("recorder"), NoopRecorder)
    assert set(json.loads(json.dumps(params))) == {"user_id", "scope_id", "session_id", "thread_id"}


@pytest.mark.parametrize("failure", [TimeoutError(), ValueError("do not export")])
async def test_one_prefetch_two_attempts_and_cached_result(traces, failure):
    root, exporter, _, _ = traces
    plugin = MockMemoryProvider()
    plugin.prefetch = AsyncMock(side_effect=[failure, ""])
    rail = ExternalMemoryRail(plugin)
    rail.PREFETCH_RETRY_DELAY = 0
    await rail.before_invoke(make_context())
    assert await rail._get_prefetched_context(make_context()) == ""
    assert await rail._get_prefetched_context(make_context()) == ""
    (span,) = _spans(exporter, "search_memory")
    assert span.parent == root.context
    assert span.attributes["gen_ai.operation.name"] == "search_memory"
    assert "gen_ai.memory.record.count" not in span.attributes
    assert [e.name for e in span.events] == ["jiuwen.memory.attempt"] * 2
    expected = "timeout" if isinstance(failure, asyncio.TimeoutError) else "error"
    assert [e.attributes["jiuwen.memory.outcome"] for e in span.events] == [expected, "returned"]
    assert [e.attributes["jiuwen.memory.attempt.number"] for e in span.events] == [1, 2]
    assert all(e.attributes["jiuwen.memory.duration_ms"] >= 0 for e in span.events)
    assert span.attributes["jiuwen.memory.outcome"] == "returned"
    (wait,) = root.events
    assert wait.name == "jiuwen.memory.prefetch.wait"
    assert wait.attributes["jiuwen.memory.wait"] == "done"
    assert wait.attributes["jiuwen.memory.operation_id"] == span.attributes["jiuwen.memory.operation_id"]


@pytest.mark.parametrize("cancel", [False, True])
async def test_foreground_budget_is_not_a_query_timeout(traces, cancel):
    root, exporter, _, _ = traces
    gate, started = asyncio.Event(), asyncio.Event()

    async def late(*args, **kwargs):
        started.set()
        await gate.wait()
        return "answer"

    plugin = MockMemoryProvider()
    plugin.prefetch = AsyncMock(side_effect=late)
    rail = ExternalMemoryRail(plugin)
    rail.PREFETCH_WAIT_BUDGET = 0
    ctx = make_context()
    await rail.before_invoke(ctx)
    assert await rail._get_prefetched_context(ctx) is None
    task = rail._prefetch_state.get().task
    await asyncio.wait_for(started.wait(), timeout=2)
    assert root.events[0].attributes["jiuwen.memory.wait"] == "pending"
    if cancel:
        await rail.after_invoke(ctx)
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        gate.set()
        assert await task == "answer"
    (span,) = _spans(exporter, "search_memory")
    (attempt,) = span.events
    assert attempt.attributes["jiuwen.memory.outcome"] == ("cancelled" if cancel else "returned")
    plugin.prefetch.assert_awaited_once()


@pytest.mark.parametrize("already_running", [True, False])
async def test_late_sync_keeps_original_parent_after_request_flush(traces, already_running):
    root, exporter, tracker, tracer = traces
    started, release = asyncio.Event(), asyncio.Event()
    root_state_at_entry = []

    async def sync(*args, **kwargs):
        root_state_at_entry.append(root.is_recording())
        started.set()
        await release.wait()
        trace.get_current_span().add_event("ack")

    plugin = MockMemoryProvider()
    plugin.sync_turn = AsyncMock(side_effect=sync)
    rail = ExternalMemoryRail(plugin)
    ctx = make_context()
    ctx.inputs.result = {"output": "done"}
    await rail.before_invoke(ctx)
    await rail.after_invoke(ctx)
    if already_running:
        await asyncio.wait_for(started.wait(), timeout=2)
    (scheduled,) = root.events
    assert scheduled.name == "jiuwen.memory.sync.scheduled"
    tracker.flush_spans_for_trace(root.context.trace_id, exclude_span_id=root.context.span_id)
    root.end()
    second = tracer.start_span("B", attributes={OJ_REQUEST_ID: "B", OJ_SESSION_ID: "same"})
    with use_request(RequestSnapshot.from_root(second)):
        release.set()
        await asyncio.wait_for(rail._sync_task, timeout=2)
        assert not second.events
        assert current_request().request_id == "B"
    second.end()
    (span,) = _spans(exporter, "jiuwen.memory.sync_turn")
    assert span.parent == root.context
    assert span.context.trace_id == root.context.trace_id
    assert span.end_time >= root.end_time
    assert root_state_at_entry == [already_running]
    assert span.attributes[OJ_REQUEST_ID] == "A"
    assert span.attributes["jiuwen.memory.operation_id"] == scheduled.attributes["jiuwen.memory.operation_id"]
    assert span.attributes["jiuwen.memory.outcome"] == "returned"
    assert [event.name for event in span.events] == ["ack"]


async def test_telemetry_failure_never_retries_the_plugin(traces, monkeypatch):
    root, exporter, _, _ = traces
    plugin = MockMemoryProvider()

    async def prefetch(*args, **kwargs):
        assert current_request() is None
        return "value"

    plugin.prefetch = AsyncMock(side_effect=prefetch)
    rail = ExternalMemoryRail(plugin)
    monkeypatch.setattr(observability, "get_tracer", Mock(side_effect=RuntimeError("unavailable")))
    ctx = make_context()
    await rail.before_invoke(ctx)
    assert await rail._get_prefetched_context(ctx) == "value"
    plugin.prefetch.assert_awaited_once()
    assert not _spans(exporter, "search_memory")
    assert current_request().root_context == root.context


async def test_tool_call_requires_the_exact_sdk_id_and_request(traces, monkeypatch):
    root, _, _, tracer = traces
    span = tracer.start_span(
        "tool.lookup",
        context=trace.set_span_in_context(root),
        attributes={GEN_AI_TOOL_NAME: "lookup", GEN_AI_TOOL_CALL_ID: "outer"},
    )
    monkeypatch.setattr(observability, "get_current_tool_span", lambda: span)
    assert observability.tool_span("lookup", "outer") is span
    assert span.attributes[OJ_REQUEST_ID] == "A"
    assert span.attributes[OJ_AGENT_MODE] == "test"
    for name, call_id in [("lookup", "inner"), ("other", "outer"), ("lookup", None)]:
        with observability.activate(observability.tool_span(name, call_id)):
            assert current_request() is None
        assert current_request().root_context == root.context
    span.set_attribute(OJ_REQUEST_ID, "other")
    assert observability.tool_span("lookup", "outer") is None
    span.end()


async def test_shutdown_cancels_pending_sync_before_plugin_close(traces):
    _, exporter, _, _ = traces
    plugin = MockMemoryProvider()
    calls = []
    started = asyncio.Event()

    async def sync(*args, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            calls.append("cancel")

    plugin.sync_turn = sync
    plugin.shutdown = AsyncMock(side_effect=lambda: calls.append("close"))
    rail = ExternalMemoryRail(plugin)
    ctx = make_context()
    ctx.inputs.result = {"output": "done"}
    await rail.before_invoke(ctx)
    await rail.after_invoke(ctx)
    await asyncio.wait_for(started.wait(), timeout=2)
    await drain_external_memory(timeout=0)
    assert calls == ["cancel", "close"]
    assert not rail._pending_sync_tasks
    (span,) = _spans(exporter, "jiuwen.memory.sync_turn")
    assert span.attributes["jiuwen.memory.outcome"] == "cancelled"
    assert span.status.status_code == trace.StatusCode.ERROR


async def test_warm_reuse_waits_for_previous_close_and_initializes_once():
    plugin = MockMemoryProvider()
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def initialize(**kwargs):
        calls.append("init")
        await asyncio.sleep(0)

    async def close():
        started.set()
        await release.wait()
        calls.append("close")

    plugin.initialize = initialize
    plugin.shutdown = close
    rail = ExternalMemoryRail(plugin)
    await asyncio.gather(rail.before_invoke(make_context()), rail.before_invoke(make_context()))
    rail.uninit(None)
    await asyncio.wait_for(started.wait(), timeout=2)
    next_round = asyncio.create_task(rail.before_invoke(make_context()))
    await asyncio.sleep(0)
    assert calls == ["init"]
    release.set()
    await asyncio.wait_for(next_round, timeout=2)
    await drain_external_memory()
    assert calls == ["init", "close", "init", "close"]


async def test_sync_failure_preserves_breaker_and_omits_exception_body(traces):
    _, exporter, _, _ = traces
    plugin = MockMemoryProvider()
    plugin.sync_turn = AsyncMock(side_effect=RuntimeError("private message"))
    rail = ExternalMemoryRail(plugin)
    ctx = make_context()
    ctx.inputs.result = {"output": "done"}
    await rail.before_invoke(ctx)
    await rail.after_invoke(ctx)
    await rail._sync_task
    assert rail._sync_consecutive_failures == 1
    (span,) = _spans(exporter, "jiuwen.memory.sync_turn")
    assert span.attributes["jiuwen.memory.outcome"] == "error"
    assert span.status.status_code == trace.StatusCode.ERROR
    assert "private message" not in span.to_json()


async def test_exhausted_prefetch_ends_one_failed_span(traces):
    _, exporter, _, _ = traces
    plugin = MockMemoryProvider()
    plugin.prefetch = AsyncMock(side_effect=TimeoutError())
    rail = ExternalMemoryRail(plugin)
    rail.PREFETCH_RETRY_DELAY = 0
    ctx = make_context()
    await rail.before_invoke(ctx)
    assert await rail._get_prefetched_context(ctx) is None
    (span,) = _spans(exporter, "search_memory")
    assert span.status.status_code == trace.StatusCode.ERROR
    assert len(span.events) == rail.PREFETCH_MAX_ATTEMPTS == plugin.prefetch.await_count
    assert all(e.attributes["jiuwen.memory.outcome"] == "timeout" for e in span.events)
