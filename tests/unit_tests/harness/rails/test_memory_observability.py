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

from openjiuwen.core.foundation.tool.base import ToolCard
from openjiuwen.core.foundation.tool.function.function import LocalFunction
from openjiuwen.extensions.observability.semconv import (
    GEN_AI_TOOL_CALL_ID,
    GEN_AI_TOOL_NAME,
    OJ_AGENT_MODE,
    OJ_REQUEST_ID,
    OJ_SESSION_ID,
)
from openjiuwen.extensions.observability.span_context import (
    MEMORY_TRACER_NAME,
    ActiveSpanTracker,
    bind_request_root,
    clear_tool_span_context,
    get_bound_root_span,
    get_current_request_id,
    pop_tool_span,
    push_tool_span,
)
from openjiuwen.harness.rails.memory import observability
from openjiuwen.harness.rails.memory.external_memory_rail import ExternalMemoryRail, drain_external_memory
from tests.unit_tests.harness.rails.test_external_memory_prefetch import make_context
from tests.unit_tests.harness.rails.test_external_memory_rail import (
    MockMemoryProvider,
    _invoke_ctx,
    _model_ctx,
    _wired_rail,
)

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
    with bind_request_root(root):
        yield root, exporter, tracker, tracer
    if root.is_recording():
        root.end()
    tp.shutdown()


def _spans(exporter, name):
    return [span for span in exporter.get_finished_spans() if span.name == name]


async def test_init_passes_only_business_kwargs_once_per_provider():
    plugin = MockMemoryProvider()
    plugin.initialize = AsyncMock()
    rail = ExternalMemoryRail(plugin)
    await rail.before_invoke(make_context())
    await rail.before_invoke(make_context())
    plugin.initialize.assert_awaited_once()
    params = plugin.initialize.await_args.kwargs
    assert set(json.loads(json.dumps(params))) == {"user_id", "scope_id", "session_id", "thread_id"}
    # No custom recorder is declared or injected any more.
    assert not hasattr(plugin, "supports_memory_observability")
    assert not hasattr(rail, "_recorder")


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
    with bind_request_root(second):
        release.set()
        await asyncio.wait_for(rail._sync_task, timeout=2)
        assert not second.events
        assert get_bound_root_span() is second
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


async def test_sync_keeps_parent_that_ends_while_waiting_for_previous_sync(traces):
    root, exporter, _, _ = traces
    rail = ExternalMemoryRail(MockMemoryProvider())
    ctx = make_context()
    ctx.inputs.result = {"output": "done"}
    await rail.before_invoke(ctx)

    release = asyncio.Event()

    async def previous_sync():
        await release.wait()
        root.end()

    rail._sync_task = asyncio.create_task(previous_sync())
    release.set()
    await rail.after_invoke(ctx)
    await rail._sync_task

    (span,) = _spans(exporter, "jiuwen.memory.sync_turn")
    assert span.parent == root.context
    assert span.start_time >= root.end_time
    assert not root.events


async def test_telemetry_failure_never_retries_the_plugin(traces, monkeypatch):
    root, exporter, _, _ = traces
    plugin = MockMemoryProvider()

    async def prefetch(*args, **kwargs):
        # Neither the request snapshot nor an outer native span may leak in.
        assert get_bound_root_span() is None
        assert trace.get_current_span() is trace.INVALID_SPAN
        return "value"

    plugin.prefetch = AsyncMock(side_effect=prefetch)
    rail = ExternalMemoryRail(plugin)
    monkeypatch.setattr(observability, "get_tracer", Mock(side_effect=RuntimeError("unavailable")))
    ctx = make_context()
    await rail.before_invoke(ctx)
    assert await rail._get_prefetched_context(ctx) == "value"
    plugin.prefetch.assert_awaited_once()
    assert not _spans(exporter, "search_memory")
    assert get_bound_root_span() is root


@pytest.mark.parametrize("target", ["unmatched", "not_sampled", "activation_failure"])
async def test_unmatched_operation_masks_request_and_current_span(traces, monkeypatch, target):
    root, _, _, tracer = traces
    span = None
    if target == "not_sampled":
        span = trace.NonRecordingSpan(root.get_span_context())
    elif target == "activation_failure":
        span = tracer.start_span("tool.lookup", context=trace.set_span_in_context(root))

    calls = []
    with trace.use_span(root, end_on_exit=False):
        if target == "activation_failure":

            def failing_use_span(*args, **kwargs):
                raise RuntimeError("activation failed")

            monkeypatch.setattr(observability.trace, "use_span", failing_use_span)
        with observability.activate(span):
            calls.append("business")
            assert get_bound_root_span() is None
            assert trace.get_current_span() is trace.INVALID_SPAN
            trace.get_current_span().add_event("must.not.reach.root")
        # Leaving the scope restores both the outer request and the outer span.
        assert get_bound_root_span() is root
        assert trace.get_current_span() is root
    assert calls == ["business"]
    assert not root.events
    if span is not None and span.is_recording():
        span.end()


async def test_business_failure_is_not_swallowed_by_isolation(traces):
    root, _, _, _ = traces
    with trace.use_span(root, end_on_exit=False):
        with pytest.raises(RuntimeError, match="boom"), observability.activate(None):
            raise RuntimeError("boom")
        assert get_bound_root_span() is root
        assert trace.get_current_span() is root
    assert not root.events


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
    with trace.use_span(root, end_on_exit=False):
        for name, call_id in [("lookup", "inner"), ("other", "outer"), ("lookup", None), ("lookup", "")]:
            with observability.activate(observability.tool_span(name, call_id)):
                assert get_bound_root_span() is None
                assert trace.get_current_span() is trace.INVALID_SPAN
            assert get_bound_root_span() is root
            assert trace.get_current_span() is root
    span.set_attribute(OJ_REQUEST_ID, "other")
    assert observability.tool_span("lookup", "outer") is None
    span.end()
    assert observability.tool_span("lookup", "outer") is None


async def test_same_name_tool_calls_bind_to_their_own_invocation(traces):
    root, _, _, tracer = traces
    spans = []
    try:
        for call_id in ("call-1", "call-2"):
            span = tracer.start_span(
                "tool.lookup",
                context=trace.set_span_in_context(root),
                attributes={GEN_AI_TOOL_NAME: "lookup", GEN_AI_TOOL_CALL_ID: call_id},
            )
            spans.append(span)
            push_tool_span("lookup", span)
            with observability.activate(observability.tool_span("lookup", call_id)):
                assert trace.get_current_span() is span
                trace.get_current_span().add_event("recall", {"call": call_id})
            pop_tool_span("lookup")
        # A stale invocation ID never borrows the newest same-name span.
        push_tool_span("lookup", spans[1])
        with observability.activate(observability.tool_span("lookup", "call-1")):
            assert get_bound_root_span() is None
            assert trace.get_current_span() is trace.INVALID_SPAN
        pop_tool_span("lookup")
    finally:
        clear_tool_span_context()
        for span in spans:
            span.end()
    assert [[event.attributes["call"] for event in span.events] for span in spans] == [["call-1"], ["call-2"]]


async def test_real_tool_call_binds_only_its_own_invocation(traces):
    root, _, _, tracer = traces
    spans = {q: tracer.start_span("tool.memory_search", context=trace.set_span_in_context(root),
                                 attributes={GEN_AI_TOOL_NAME: "memory_search", GEN_AI_TOOL_CALL_ID: c})
             for q, c in (("q1", "call-1"), ("q2", "call-2"))}

    async def _func(**kw):
        q = kw["query"]
        span = trace.get_current_span()
        expected = (spans[q], root) if q in spans else (trace.INVALID_SPAN, None)
        assert (span, get_bound_root_span(), kw) == (*expected, {"query": q})
        if q in spans:
            span.add_event("recall", {"query": q})
        return q

    tool = LocalFunction(ToolCard(id="external_memory_mock_memory_search", name="memory_search",
                                  input_params={"type": "object", "properties": {"query": {"type": "string"}}}),
                         _func, invoke_scope=observability.tool_call)

    async def _call(query, call_id, span):
        push_tool_span("memory_search", span)
        try:
            await asyncio.sleep(0)
            return await tool.invoke({"query": query}, tool_call_id=call_id)
        finally:
            assert pop_tool_span("memory_search") is span

    try:
        gathered = asyncio.gather(_call("q1", "call-1", spans["q1"]), _call("q2", "call-2", spans["q2"]))
        assert await gathered == ["q1", "q2"]
        with trace.use_span(root, end_on_exit=False):
            assert await _call("masked", "stale", spans["q1"]) == "masked"
            assert (get_bound_root_span(), trace.get_current_span()) == (root, root)
        assert [[e.attributes["query"] for e in s.events] for s in spans.values()] == [["q1"], ["q2"]]
    finally:
        clear_tool_span_context()
        for span in spans.values():
            span.end()


async def test_plugin_child_span_stays_under_the_operation_and_survives_flush(traces):
    root, exporter, tracker, _ = traces
    started, release = asyncio.Event(), asyncio.Event()
    children = []

    async def sync(*args, **kwargs):
        with observability.get_tracer(MEMORY_TRACER_NAME).start_as_current_span("vector_search") as child:
            children.append(child)
            child.add_event("lookup", {"count": 3})
            started.set()
            await release.wait()
        # Back on the framework's sync span once the plugin scope exits.
        trace.get_current_span().add_event("ack")

    plugin = MockMemoryProvider()
    plugin.sync_turn = AsyncMock(side_effect=sync)
    rail = ExternalMemoryRail(plugin)
    ctx = make_context()
    ctx.inputs.result = {"output": "done"}
    await rail.before_invoke(ctx)
    await rail.after_invoke(ctx)
    await asyncio.wait_for(started.wait(), timeout=2)
    tracker.flush_spans_for_trace(root.context.trace_id, exclude_span_id=root.context.span_id)
    root.end()
    assert children[0].is_recording()
    release.set()
    await asyncio.wait_for(rail._sync_task, timeout=2)
    (sync_span,) = _spans(exporter, "jiuwen.memory.sync_turn")
    (child,) = _spans(exporter, "vector_search")
    assert child.parent == sync_span.context
    assert child.instrumentation_scope.name == MEMORY_TRACER_NAME
    assert [event.name for event in child.events] == ["lookup"]
    assert [event.name for event in sync_span.events] == ["ack"]
    assert sync_span.parent == root.context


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


async def test_prepared_recall_shares_operation_with_first_wait(traces):
    root, exporter, _, _ = traces
    provider = MockMemoryProvider()
    provider.prefetch_on_invoke = True
    rail, agent = _wired_rail(provider)
    rail.prepare_recall("A", "hello")
    ctx = _invoke_ctx(agent, "wrapped", "hello")
    ctx.inputs.run_context.extra["request_id"] = "A"
    await rail.before_invoke(ctx)
    model = _model_ctx(agent, "wrapped", "hello")
    assert await rail._get_prefetched_context(model) == "Memory context for: hello"
    assert await rail._get_prefetched_context(model) == "Memory context for: hello"
    assert [call["query"] for call in provider.prefetch_calls] == ["hello"]
    (span,) = _spans(exporter, "search_memory")
    assert span.parent == root.context
    assert [(e.name, e.attributes["jiuwen.memory.attempt.number"]) for e in span.events] == [
        ("jiuwen.memory.attempt", 1)
    ]
    (wait,) = root.events
    assert wait.name == "jiuwen.memory.prefetch.wait"
    assert wait.attributes["jiuwen.memory.operation_id"] == span.attributes["jiuwen.memory.operation_id"]
    rail._finish_prefetch(ctx)


@pytest.mark.parametrize("request_id", ["A", "B"])
async def test_prepared_recall_isolates_explicit_request_from_inherited_root(traces, request_id):
    root, exporter, *_ = traces
    provider = MockMemoryProvider()
    provider.prefetch_on_invoke = True
    seen = []
    search = provider.prefetch

    async def prefetch(query, **kwargs):
        seen.append((get_current_request_id(), get_bound_root_span()))
        return await search(query, **kwargs)

    provider.prefetch = prefetch
    rail, agent = _wired_rail(provider)
    with bind_request_root(None if request_id == "A" else root):
        rail.prepare_recall(request_id, "hello")
    ctx = _invoke_ctx(agent, "wrapped", "hello")
    ctx.inputs.run_context.extra["request_id"] = request_id
    await rail.before_invoke(ctx)
    assert await rail._get_prefetched_context(_model_ctx(agent, "wrapped", "hello")) == "Memory context for: hello"
    assert seen == [(request_id, None)]
    assert not _spans(exporter, "search_memory") and not root.events
    rail._finish_prefetch(ctx)
