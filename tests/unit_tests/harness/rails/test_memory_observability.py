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


def _spans(exporter, name):
    return [span for span in exporter.get_finished_spans() if span.name == name]


def _completed_ctx():
    ctx = make_context()
    ctx.inputs.result = {"output": "done"}
    return ctx


async def test_init_passes_only_business_kwargs_once_per_provider():
    plugin = MockMemoryProvider()
    plugin.initialize = AsyncMock()
    rail = ExternalMemoryRail(plugin)
    await rail.before_invoke(make_context())
    await rail.before_invoke(make_context())
    plugin.initialize.assert_awaited_once()
    params = plugin.initialize.await_args.kwargs
    assert set(json.loads(json.dumps(params))) == {"user_id", "scope_id", "session_id", "thread_id"}


async def test_prefetch_retries_caches_and_exports_native_fields(traces):
    root, exporter, _, _ = traces
    plugin = MockMemoryProvider()
    plugin.prefetch = AsyncMock(side_effect=[TimeoutError(), ValueError("do not export"), "context"])

    async def sync(*args, **kwargs):
        trace.get_current_span().add_event("ack", {"count": 1})

    plugin.sync_turn = AsyncMock(side_effect=sync)
    rail = ExternalMemoryRail(plugin)
    rail.PREFETCH_RETRY_DELAY = 0
    ctx = _completed_ctx()
    await rail.before_invoke(ctx)
    assert await rail._get_prefetched_context(ctx) == "context"
    assert await rail._get_prefetched_context(ctx) == "context"
    await rail.after_invoke(ctx)
    await asyncio.wait_for(rail._sync_task, timeout=2)
    assert plugin.prefetch.await_count == 3
    plugin.sync_turn.assert_awaited_once()
    (search,) = _spans(exporter, "jiuwen.memory.prefetch")
    (sync_span,) = _spans(exporter, "jiuwen.memory.sync_turn")
    assert search.parent == sync_span.parent == root.context
    assert dict(search.attributes) == {
        OJ_SESSION_ID: "same",
        OJ_REQUEST_ID: "A",
        OJ_AGENT_MODE: "test",
        GEN_AI_OPERATION_NAME: "search_memory",
    }
    assert dict(sync_span.attributes) == {OJ_SESSION_ID: "same", OJ_REQUEST_ID: "A", OJ_AGENT_MODE: "test"}
    assert "do not export" not in search.to_json()
    assert not search.events and [event.name for event in sync_span.events] == ["ack"]
    assert search.status.status_code != trace.StatusCode.ERROR
    assert sync_span.status.status_code != trace.StatusCode.ERROR
    assert not root.events


@pytest.mark.parametrize("timeout", [False, True], ids=["empty", "exhausted"])
async def test_only_exhausted_prefetch_marks_an_empty_result_as_failed(traces, timeout):
    root, exporter, _, _ = traces
    plugin = MockMemoryProvider()
    plugin.prefetch = AsyncMock(return_value=None, side_effect=TimeoutError() if timeout else None)
    rail = ExternalMemoryRail(plugin)
    rail.PREFETCH_RETRY_DELAY = 0
    ctx = make_context()
    await rail.before_invoke(ctx)
    assert await rail._get_prefetched_context(ctx) is None
    assert plugin.prefetch.await_count == (rail.PREFETCH_MAX_ATTEMPTS if timeout else 1)
    (span,) = _spans(exporter, "jiuwen.memory.prefetch")
    assert span.parent == root.context
    assert (span.status.status_code == trace.StatusCode.ERROR) == timeout
    assert not span.events and not root.events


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
    (span,) = _spans(exporter, "jiuwen.memory.prefetch")
    assert span.parent == root.context and not span.events
    assert (span.status.status_code == trace.StatusCode.ERROR) == cancel
    plugin.prefetch.assert_awaited_once()
    assert not root.events


@pytest.mark.parametrize("already_running", [True, False])
async def test_late_sync_keeps_original_parent_after_request_flush(traces, already_running):
    root, exporter, tracker, tracer = traces
    started, release = asyncio.Event(), asyncio.Event()
    root_state_at_entry = []

    async def sync(*args, **kwargs):
        root_state_at_entry.append(root.is_recording())
        with observability_setup.get_tracer(MEMORY_TRACER_NAME).start_as_current_span("vector_search") as child:
            started.set()
            await release.wait()
            child.add_event("lookup", {"count": 3})
        trace.get_current_span().add_event("ack")

    plugin = MockMemoryProvider()
    plugin.sync_turn = AsyncMock(side_effect=sync)
    rail = ExternalMemoryRail(plugin)
    ctx = _completed_ctx()
    await rail.before_invoke(ctx)
    await rail.after_invoke(ctx)
    assert not root.events
    if already_running:
        await asyncio.wait_for(started.wait(), timeout=2)
    tracker.flush_spans_for_trace(root.context.trace_id, exclude_span_id=root.context.span_id)
    root.end()
    with (
        tracer.start_span("B", attributes={OJ_REQUEST_ID: "B", OJ_SESSION_ID: "same"}) as second,
        bind_root_span_context(second, session_id="same", request_id="B"),
    ):
        release.set()
        await asyncio.wait_for(rail._sync_task, timeout=2)
        assert not second.events and get_bound_root_span() is second
    (span,) = _spans(exporter, "jiuwen.memory.sync_turn")
    (child,) = _spans(exporter, "vector_search")
    assert child.parent == span.context and child.instrumentation_scope.name == MEMORY_TRACER_NAME
    assert [event.name for event in child.events] == ["lookup"]
    assert span.parent == root.context and span.context.trace_id == root.context.trace_id
    assert span.end_time >= root.end_time and root_state_at_entry == [already_running]
    assert [span.attributes[k] for k in (OJ_REQUEST_ID, OJ_SESSION_ID, OJ_AGENT_MODE)] == ["A", "same", "test"]
    assert GEN_AI_OPERATION_NAME not in span.attributes
    assert [event.name for event in span.events] == ["ack"] and not root.events


async def test_sync_keeps_parent_that_ends_while_waiting_for_previous_sync(traces):
    root, exporter, _, _ = traces
    rail = ExternalMemoryRail(MockMemoryProvider())
    ctx = _completed_ctx()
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
    assert span.parent == root.context and span.start_time >= root.end_time
    assert not span.events and not root.events


@pytest.mark.parametrize("target", ["unmatched", "not_sampled", "activation_failure", "tracer_failure"])
async def test_unavailable_operation_span_masks_request_and_current_span(traces, monkeypatch, target):
    root, exporter, _, _ = traces
    provider = MockMemoryProvider()
    provider.prefetch_on_invoke = True
    seen, created, exited = [], [], []

    async def prefetch(query, **kwargs):
        seen.append((get_bound_root_span(), trace.get_current_span()))
        trace.get_current_span().add_event("must.not.reach.root")
        return "value"

    @contextmanager
    def start_current_span(name, **kwargs):
        created.append(name)
        if target == "activation_failure":
            raise RuntimeError("activation failed")
        try:
            yield trace.NonRecordingSpan(root.get_span_context()) if target == "not_sampled" else None
        finally:
            if target == "not_sampled":
                exited.append(True)

    provider.prefetch = prefetch
    rail, _ = _wired_rail(provider)
    rail.PREFETCH_RETRY_DELAY = 0
    if target == "tracer_failure":
        monkeypatch.setattr(observability_setup, "get_tracer", Mock(side_effect=RuntimeError("unavailable")))
    else:
        monkeypatch.setattr(
            observability_setup, "get_tracer", lambda name: Mock(start_as_current_span=start_current_span)
        )
    request_id = "B" if target == "unmatched" else "A"
    try:
        with trace.use_span(root, end_on_exit=False):
            rail.prepare_recall(request_id, "hello")
            entry = rail._prepared[request_id]
            await entry.init
            assert await asyncio.wait_for(entry.state.task, timeout=2) == "value"
            assert get_bound_root_span() is root and trace.get_current_span() is root
    finally:
        await rail.discard_prepared_recall(request_id)
    assert seen == [(None, trace.INVALID_SPAN)]
    assert created == (["jiuwen.memory.prefetch"] if target in ("not_sampled", "activation_failure") else [])
    assert exited == ([True] if target == "not_sampled" else [])
    assert not root.events and not _spans(exporter, "jiuwen.memory.prefetch")


@pytest.mark.parametrize("has_tool_span", [True, False])
async def test_real_memory_rail_tool_keeps_framework_span_and_runs_plugin_once(traces, has_tool_span):
    root, exporter, _, tracer = traces
    provider = MockMemoryProvider()
    schema = provider.get_tool_schemas()[0]
    schema["parameters"] = {"type": "object", "properties": {"query": {"type": "string"}}}
    provider.get_tool_schemas = lambda: [schema]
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
            assert get_current_tool_span() is tool_span and trace.get_current_span() is root
        assert calls == [("memory_search", {"query": "case"}, tool_span, root)]
        assert not exporter.get_finished_spans()
        if tool_span is not None:
            assert tool_span.is_recording()
    finally:
        clear_tool_span_context()
        if tool_span is not None:
            tool_span.end()


async def test_sync_failure_preserves_breaker_and_omits_exception_body(traces):
    root, exporter, _, _ = traces
    plugin = MockMemoryProvider()
    plugin.sync_turn = AsyncMock(side_effect=RuntimeError("private message"))
    rail = ExternalMemoryRail(plugin)
    ctx = _completed_ctx()
    await rail.before_invoke(ctx)
    await rail.after_invoke(ctx)
    await rail._sync_task
    assert rail._sync_consecutive_failures == 1 and plugin.sync_turn.await_count == 1
    (span,) = _spans(exporter, "jiuwen.memory.sync_turn")
    assert span.status.status_code == trace.StatusCode.ERROR and not span.events
    assert "private message" not in span.to_json() and not root.events


@pytest.mark.parametrize("request_id, has_root", [("A", True), ("B", True), ("A", False)])
async def test_prepared_recall_reuses_one_search_only_under_the_matching_root(traces, request_id, has_root):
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
    with bind_root_span_context(root if has_root else None, session_id="same", request_id="A" if has_root else ""):
        rail.prepare_recall(request_id, "hello")
    ctx = _invoke_ctx(agent, "wrapped", "hello")
    ctx.inputs.run_context.extra["request_id"] = request_id
    await rail.before_invoke(ctx)
    model = _model_ctx(agent, "wrapped", "hello")
    assert await rail._get_prefetched_context(model) == "Memory context for: hello"
    assert await rail._get_prefetched_context(model) == "Memory context for: hello"
    assert [call["query"] for call in provider.prefetch_calls] == ["hello"]
    searches = _spans(exporter, "jiuwen.memory.prefetch")
    if has_root and request_id == "A":
        assert seen == [(request_id, root)]
        (search_span,) = searches
        assert search_span.parent == root.context
        assert search_span.attributes[OJ_REQUEST_ID] == request_id
        assert search_span.attributes[GEN_AI_OPERATION_NAME] == "search_memory"
    else:
        assert seen == [(request_id, None)]
        assert not searches
    assert not root.events
    rail._finish_prefetch(ctx)


async def test_root_without_request_id_backfills_only_on_matching_evidence(traces):
    _, exporter, _, tracer = traces
    provider = MockMemoryProvider()
    provider.prefetch_on_invoke = True
    rail = ExternalMemoryRail(provider)
    with tracer.start_span("team") as root, bind_root_span_context(root, session_id="same", request_id="A"):
        for request_id in ("A", "B"):
            rail.prepare_recall(request_id, "hello")
            entry = rail._prepared[request_id]
            await entry.init
            await asyncio.wait_for(entry.state.task, timeout=2)
            await rail.discard_prepared_recall(request_id)
        (search,) = _spans(exporter, "jiuwen.memory.prefetch")
        assert search.parent == root.context
        assert search.attributes[OJ_REQUEST_ID] == "A"
