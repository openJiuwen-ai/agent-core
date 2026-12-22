# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""External memory operation ownership and lifetime."""

import asyncio
import json
from contextlib import contextmanager
from unittest.mock import AsyncMock, Mock

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from openjiuwen.core.foundation.tool.function.function import LocalFunction
from openjiuwen.extensions.observability import setup as observability_setup
from openjiuwen.extensions.observability.semconv import (
    GEN_AI_OPERATION_NAME,
    GEN_AI_TOOL_NAME,
    OJ_AGENT_MODE,
    OJ_REQUEST_ID,
    OJ_SESSION_ID,
)
from openjiuwen.extensions.observability.span_context import (
    MEMORY_TRACER_NAME,
    ActiveSpanTracker,
    bind_root_span_context,
    clear_tool_span_context,
    get_bound_root_span,
    get_current_request_id,
    get_current_tool_span,
    pop_tool_span,
    push_tool_span,
)
from openjiuwen.harness.rails.memory.external_memory_rail import ExternalMemoryRail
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
    monkeypatch.setattr(observability_setup, "get_tracer", tp.get_tracer)
    tracer = tp.get_tracer("test")
    root = tracer.start_span("root", attributes={OJ_SESSION_ID: "same", OJ_REQUEST_ID: "A", OJ_AGENT_MODE: "test"})
    with bind_root_span_context(root, session_id="same", request_id="A"):
        yield root, exporter, tracker, tracer
    if root.is_recording():
        root.end()
    tp.shutdown()


_LEGACY_EVENTS = {
    "jiuwen.memory.attempt",
    "jiuwen.memory.prefetch.wait",
    "jiuwen.memory.sync.scheduled",
}
_LEGACY_ATTRIBUTES = {
    "jiuwen.memory.operation_id",
    "jiuwen.memory.outcome",
    "jiuwen.memory.attempt.number",
    "jiuwen.memory.duration_ms",
    "jiuwen.memory.wait",
    "gen_ai.memory.record.count",
}


def _spans(exporter, name):
    return [span for span in exporter.get_finished_spans() if span.name == name]


def _assert_no_legacy(*spans):
    for span in spans:
        assert _LEGACY_EVENTS.isdisjoint(event.name for event in span.events)
        assert _LEGACY_ATTRIBUTES.isdisjoint(span.attributes)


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
    assert plugin.prefetch.await_count == 2
    (span,) = _spans(exporter, "search_memory")
    assert span.parent == root.context
    assert span.attributes[GEN_AI_OPERATION_NAME] == "search_memory"
    assert span.status.status_code != trace.StatusCode.ERROR
    assert not span.events
    assert not root.events
    _assert_no_legacy(span)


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
    assert not root.events
    if cancel:
        await rail.after_invoke(ctx)
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        gate.set()
        assert await task == "answer"
    (span,) = _spans(exporter, "search_memory")
    assert span.parent == root.context
    assert not span.events
    if cancel:
        assert span.status.status_code == trace.StatusCode.ERROR
    else:
        assert span.status.status_code != trace.StatusCode.ERROR
    plugin.prefetch.assert_awaited_once()
    assert not root.events
    _assert_no_legacy(span)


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
    assert not root.events
    if already_running:
        await asyncio.wait_for(started.wait(), timeout=2)
    tracker.flush_spans_for_trace(root.context.trace_id, exclude_span_id=root.context.span_id)
    root.end()
    second = tracer.start_span("B", attributes={OJ_REQUEST_ID: "B", OJ_SESSION_ID: "same"})
    with bind_root_span_context(second, session_id="same", request_id="B"):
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
    assert span.attributes[OJ_SESSION_ID] == "same"
    assert span.attributes[OJ_AGENT_MODE] == "test"
    assert GEN_AI_OPERATION_NAME not in span.attributes
    assert [event.name for event in span.events] == ["ack"]
    assert not root.events
    _assert_no_legacy(span)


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
    assert not span.events
    assert not root.events
    _assert_no_legacy(span)


async def test_telemetry_failure_never_retries_the_plugin(traces, monkeypatch):
    root, exporter, _, _ = traces
    plugin = MockMemoryProvider()
    seen = []

    async def prefetch(*args, **kwargs):
        # Neither the request snapshot nor an outer native span may leak in.
        seen.append((get_bound_root_span(), trace.get_current_span()))
        return "value"

    plugin.prefetch = AsyncMock(side_effect=prefetch)
    rail = ExternalMemoryRail(plugin)
    rail.PREFETCH_RETRY_DELAY = 0
    monkeypatch.setattr(observability_setup, "get_tracer", Mock(side_effect=RuntimeError("unavailable")))
    ctx = make_context()
    await rail.before_invoke(ctx)
    assert await rail._get_prefetched_context(ctx) == "value"
    plugin.prefetch.assert_awaited_once()
    assert seen == [(None, trace.INVALID_SPAN)]
    assert not _spans(exporter, "search_memory")
    assert get_bound_root_span() is root
    assert not root.events


@pytest.mark.parametrize("target", ["unmatched", "not_sampled", "activation_failure"])
async def test_unmatched_operation_masks_request_and_current_span(traces, monkeypatch, target):
    root, exporter, _, _ = traces
    provider = MockMemoryProvider()
    provider.prefetch_on_invoke = True
    seen = []

    async def prefetch(query, **kwargs):
        seen.append((get_bound_root_span(), trace.get_current_span()))
        trace.get_current_span().add_event("must.not.reach.root")
        return "value"

    provider.prefetch = prefetch
    rail, _ = _wired_rail(provider)
    rail.PREFETCH_RETRY_DELAY = 0
    created, exited = [], []

    @contextmanager
    def _start_as_current_span(name, **kwargs):
        created.append(name)
        if target == "activation_failure":
            raise RuntimeError("activation failed")
        try:
            yield trace.NonRecordingSpan(root.get_span_context()) if target == "not_sampled" else None
        finally:
            if target == "not_sampled":
                exited.append(True)

    monkeypatch.setattr(
        observability_setup,
        "get_tracer",
        lambda name: Mock(start_as_current_span=_start_as_current_span),
    )
    request_id = "B" if target == "unmatched" else "A"
    try:
        with trace.use_span(root, end_on_exit=False):
            rail.prepare_recall(request_id, "hello")
            entry = rail._prepared[request_id]
            await entry.init
            assert await asyncio.wait_for(entry.state.task, timeout=2) == "value"
            assert get_bound_root_span() is root
            assert trace.get_current_span() is root
    finally:
        await rail.discard_prepared_recall(request_id)
    assert seen == [(None, trace.INVALID_SPAN)]
    assert created == ([] if target == "unmatched" else ["search_memory"])
    assert exited == ([True] if target == "not_sampled" else [])
    assert not root.events
    assert not _spans(exporter, "search_memory")


async def test_business_failure_is_not_swallowed_by_isolation(traces):
    root, exporter, _, _ = traces
    from openjiuwen.harness.rails.memory.external_memory_rail import _memory_span

    with trace.use_span(root, end_on_exit=False):
        with pytest.raises(RuntimeError, match="boom"):
            with _memory_span("search_memory", root):
                raise RuntimeError("boom")
        assert get_bound_root_span() is root
        assert trace.get_current_span() is root
    assert not root.events
    (span,) = _spans(exporter, "search_memory")
    assert span.status.status_code == trace.StatusCode.ERROR
    assert not span.events
    assert "boom" not in span.to_json()
    _assert_no_legacy(span)


@pytest.mark.parametrize("has_tool_span", [True, False])
async def test_real_memory_rail_tool_keeps_framework_span_and_runs_plugin_once(traces, has_tool_span):
    root, _, _, tracer = traces
    provider = MockMemoryProvider()
    provider.get_tool_schemas = lambda: [
        {
            "name": "memory_search",
            "description": "Search memory",
            "parameters": {"type": "object", "properties": {"query": {"type": "string"}}},
        }
    ]
    calls = []

    async def handle_tool_call(tool_name, args):
        calls.append((tool_name, args, get_current_tool_span(), trace.get_current_span()))
        return json.dumps({"ok": args["query"]})

    provider.handle_tool_call = handle_tool_call
    rail = ExternalMemoryRail(provider)
    agent = Mock(system_prompt_builder=None)
    rail.init(agent)
    card, tool = agent.ability_manager.add_ability.call_args.args
    assert card.name == "memory_search" and isinstance(tool, LocalFunction)

    tool_span = None
    if has_tool_span:
        tool_span = tracer.start_span(
            "tool.memory_search",
            context=trace.set_span_in_context(root),
            attributes={GEN_AI_TOOL_NAME: "memory_search"},
        )
        push_tool_span("memory_search", tool_span)
    try:
        with trace.use_span(root, end_on_exit=False):
            assert await tool.invoke({"query": "case"}) == {"ok": "case"}
            assert get_current_tool_span() is tool_span
            assert trace.get_current_span() is root
        assert len(calls) == 1
        tool_name, args, plugin_span, current_span = calls[0]
        assert (tool_name, args) == ("memory_search", {"query": "case"})
        assert plugin_span is tool_span
        assert current_span is root
        if tool_span is not None:
            assert tool_span.is_recording()
    finally:
        clear_tool_span_context()
        if tool_span is not None:
            tool_span.end()


async def test_same_name_tool_calls_bind_the_innermost_open_span(traces):
    root, _, _, tracer = traces
    spans = [
        tracer.start_span(
            "tool.lookup",
            context=trace.set_span_in_context(root),
            attributes={GEN_AI_TOOL_NAME: "lookup"},
            start_time=start_time,
        )
        for start_time in (1, 2)
    ]
    try:
        for span in spans:
            push_tool_span("lookup", span)
        for index in (2, 1):
            assert get_current_tool_span() is spans[index - 1]
            get_current_tool_span().add_event("recall", {"index": index})
            assert pop_tool_span("lookup") is spans[index - 1]
            assert get_current_tool_span() is (spans[0] if index == 2 else None)
    finally:
        clear_tool_span_context()
        for span in spans:
            span.end()
    assert [[event.attributes["index"] for event in span.events] for span in spans] == [[1], [2]]


async def test_plugin_child_span_stays_under_the_operation_and_survives_flush(traces):
    root, exporter, tracker, _ = traces
    started, release = asyncio.Event(), asyncio.Event()
    children = []

    async def sync(*args, **kwargs):
        with observability_setup.get_tracer(MEMORY_TRACER_NAME).start_as_current_span("vector_search") as child:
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


async def test_sync_failure_preserves_breaker_and_omits_exception_body(traces):
    root, exporter, _, _ = traces
    plugin = MockMemoryProvider()
    plugin.sync_turn = AsyncMock(side_effect=RuntimeError("private message"))
    rail = ExternalMemoryRail(plugin)
    ctx = make_context()
    ctx.inputs.result = {"output": "done"}
    await rail.before_invoke(ctx)
    await rail.after_invoke(ctx)
    await rail._sync_task
    assert rail._sync_consecutive_failures == 1
    plugin.sync_turn.assert_awaited_once()
    (span,) = _spans(exporter, "jiuwen.memory.sync_turn")
    assert span.status.status_code == trace.StatusCode.ERROR
    assert not span.events
    assert "private message" not in span.to_json()
    assert not root.events
    _assert_no_legacy(span)


async def test_exhausted_prefetch_ends_one_failed_span(traces):
    root, exporter, _, _ = traces
    plugin = MockMemoryProvider()
    plugin.prefetch = AsyncMock(side_effect=TimeoutError())
    rail = ExternalMemoryRail(plugin)
    rail.PREFETCH_RETRY_DELAY = 0
    ctx = make_context()
    await rail.before_invoke(ctx)
    assert await rail._get_prefetched_context(ctx) is None
    (span,) = _spans(exporter, "search_memory")
    assert span.status.status_code == trace.StatusCode.ERROR
    assert plugin.prefetch.await_count == rail.PREFETCH_MAX_ATTEMPTS == 3
    assert not span.events
    assert not root.events
    _assert_no_legacy(span)


async def test_successful_none_prefetch_is_not_marked_failed(traces):
    root, exporter, _, _ = traces
    plugin = MockMemoryProvider()
    plugin.prefetch = AsyncMock(return_value=None)
    rail = ExternalMemoryRail(plugin)
    rail.PREFETCH_RETRY_DELAY = 0
    ctx = make_context()
    await rail.before_invoke(ctx)
    assert await rail._get_prefetched_context(ctx) is None
    plugin.prefetch.assert_awaited_once()
    (span,) = _spans(exporter, "search_memory")
    assert span.parent == root.context
    assert span.status.status_code != trace.StatusCode.ERROR
    assert not span.events
    assert not root.events
    _assert_no_legacy(span)


async def test_exported_memory_spans_keep_only_native_fields(traces):
    root, exporter, _, _ = traces
    plugin = MockMemoryProvider()
    plugin.prefetch = AsyncMock(side_effect=[TimeoutError(), "context"])

    async def sync(*args, **kwargs):
        trace.get_current_span().add_event("ack", {"count": 1})

    plugin.sync_turn = AsyncMock(side_effect=sync)
    rail = ExternalMemoryRail(plugin)
    rail.PREFETCH_RETRY_DELAY = 0
    ctx = make_context()
    ctx.inputs.result = {"output": "done"}
    await rail.before_invoke(ctx)
    assert await rail._get_prefetched_context(ctx) == "context"
    await rail.after_invoke(ctx)
    await asyncio.wait_for(rail._sync_task, timeout=2)

    (search,) = _spans(exporter, "search_memory")
    (sync_span,) = _spans(exporter, "jiuwen.memory.sync_turn")
    plugin.sync_turn.assert_awaited_once()
    assert search.parent == root.context
    assert sync_span.parent == root.context
    assert dict(search.attributes) == {
        OJ_SESSION_ID: "same",
        OJ_REQUEST_ID: "A",
        OJ_AGENT_MODE: "test",
        GEN_AI_OPERATION_NAME: "search_memory",
    }
    assert dict(sync_span.attributes) == {
        OJ_SESSION_ID: "same",
        OJ_REQUEST_ID: "A",
        OJ_AGENT_MODE: "test",
    }
    assert not search.events
    assert [event.name for event in sync_span.events] == ["ack"]
    assert search.status.status_code != trace.StatusCode.ERROR
    assert sync_span.status.status_code != trace.StatusCode.ERROR
    assert not root.events
    _assert_no_legacy(*exporter.get_finished_spans())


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
    assert span.attributes[GEN_AI_OPERATION_NAME] == "search_memory"
    assert span.attributes[OJ_REQUEST_ID] == "A"
    assert not span.events
    assert not root.events
    _assert_no_legacy(span)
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
    bound_root = None if request_id == "A" else root
    with bind_root_span_context(
        bound_root,
        session_id="" if bound_root is None else "same",
        request_id="" if bound_root is None else "A",
    ):
        rail.prepare_recall(request_id, "hello")
    ctx = _invoke_ctx(agent, "wrapped", "hello")
    ctx.inputs.run_context.extra["request_id"] = request_id
    await rail.before_invoke(ctx)
    assert await rail._get_prefetched_context(_model_ctx(agent, "wrapped", "hello")) == "Memory context for: hello"
    assert seen == [(request_id, None)]
    assert not _spans(exporter, "search_memory") and not root.events
    rail._finish_prefetch(ctx)
