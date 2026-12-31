# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from __future__ import annotations

import asyncio
import gc
import subprocess
import sys
import threading
import weakref
from contextvars import Context
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import Mock

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan, SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.sdk.trace.sampling import ALWAYS_OFF
from opentelemetry.trace import SpanKind, StatusCode, set_span_in_context

from openjiuwen.core.foundation.llm.call_scope import LlmCallScope
from openjiuwen.extensions.observability import span_context
from openjiuwen.extensions.observability.config import ObservabilityConfig
from openjiuwen.extensions.observability.runtime import ObservabilityRuntime
from openjiuwen.extensions.observability.semconv import (
    GEN_AI_OPERATION_NAME,
    GEN_AI_CONVERSATION_ID,
    OJ_EXECUTION_SUBJECT_ID,
    OJ_SPAN_FORCED_CLOSE,
    OJ_SPAN_FORCED_CLOSE_REASON,
    OJ_TRACE_FORCED_CLOSE,
)
from openjiuwen.extensions.observability.span_context import (
    ActiveSpanTracker,
    LlmSpanState,
    advance_context_window,
    begin_trajectory_execution,
    bind_root_span_context,
    cascade_close_children,
    clear_root_span,
    clear_current_session_id,
    current_context_window_messages,
    current_trajectory_execution,
    finish_trajectory_execution,
    flush_child_spans,
    get_current_tool_span,
    get_root_span,
    next_trajectory_subject_position,
    reset_state,
    set_active_span_tracker,
    set_current_agent_span,
    set_current_session_id,
    set_root_span,
    standalone_trajectory_execution,
    push_tool_span,
    trajectory_producer,
)


def _provider() -> tuple[TracerProvider, InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return provider, exporter


def test_trajectory_release_waits_for_producer_and_rotates_only_its_subject() -> None:
    execution = begin_trajectory_execution("release-session", "main")
    other = next_trajectory_subject_position(session_id="release-session", subject_id="other")
    assert other is not None
    try:
        with trajectory_producer(execution):
            window = advance_context_window(
                session_id="release-session",
                subject_id="main",
                window_id="old",
                messages=[{"message_id": "m1"}],
            )
            assert window is not None
            finish_trajectory_execution(execution)
            assert current_context_window_messages(session_id="release-session", subject_id="main")
            assert next_trajectory_subject_position(session_id="release-session", subject_id="main") == (window[0], 2)
        assert current_context_window_messages(session_id="release-session", subject_id="main") is None
        with trajectory_producer(execution):
            assert next_trajectory_subject_position(session_id="release-session", subject_id="main") is None
        new_execution = begin_trajectory_execution("release-session", "main")
        with trajectory_producer(new_execution):
            baseline = advance_context_window(
                session_id="release-session",
                subject_id="main",
                window_id="new",
                messages=[{"message_id": "m1"}],
            )
        assert baseline is not None
        assert baseline[0] != window[0]
        assert baseline[1:] == (1, None, [], True)
        assert next_trajectory_subject_position(session_id="release-session", subject_id="other") == (other[0], 2)
    finally:
        reset_state()


def test_superseded_trajectory_execution_cannot_write_or_release_replacement() -> None:
    old = begin_trajectory_execution("replacement-session", "member")
    try:
        with trajectory_producer(old):
            new = begin_trajectory_execution("replacement-session", "member")
            assert next_trajectory_subject_position(session_id=new.session_id, subject_id=new.subject_id) is None
            with trajectory_producer(new):
                assert advance_context_window(
                    session_id=new.session_id,
                    subject_id=new.subject_id,
                    window_id="new",
                    messages=[{"message_id": "m1", "origin": "external_user"}],
                ) is not None
            finish_trajectory_execution(old)
        assert current_context_window_messages(session_id=new.session_id, subject_id=new.subject_id) == [
            {"message_id": "m1", "origin": "external_user"},
        ]
        finish_trajectory_execution(new, preserve_window=True)
        with trajectory_producer(new):
            assert next_trajectory_subject_position(session_id=new.session_id, subject_id=new.subject_id) is None
        assert current_context_window_messages(session_id=new.session_id, subject_id=new.subject_id) is not None
    finally:
        reset_state()


def test_session_roots_are_isolated_and_ambiguous_fallback_is_safe() -> None:
    provider, _ = _provider()
    tracer = provider.get_tracer("root-test")
    first = tracer.start_span("root.first")
    second = tracer.start_span("root.second")
    try:
        set_root_span(first, session_id="session-a")
        set_root_span(second, session_id="session-b")
        set_current_session_id("session-a")
        assert get_root_span() is first
        assert get_root_span(session_id="session-a") is first
        assert get_root_span(session_id="session-b") is second

        # A supervisor task can lose the bound ContextVar while preserving
        # the session identity; the current session must win over ambiguity.
        supervisor_context = Context()
        assert supervisor_context.run(set_current_session_id, "session-a") is None
        assert supervisor_context.run(get_root_span) is first

        # With no bound root or session identity, two live registry roots are
        # intentionally ambiguous and must not be guessed.
        clear_current_session_id()
        assert Context().run(get_root_span) is None
    finally:
        clear_root_span(session_id="session-a", expected_span=first)
        clear_root_span(session_id="session-b", expected_span=second)
        first.end()
        second.end()
        reset_state()
        provider.shutdown()


def test_clear_root_span_expected_identity_does_not_remove_replacement() -> None:
    provider, _ = _provider()
    tracer = provider.get_tracer("root-race-test")
    old = tracer.start_span("root.old")
    new = tracer.start_span("root.new")
    try:
        set_root_span(old, session_id="session")
        set_root_span(new, session_id="session")
        clear_root_span(session_id="session", expected_span=old)
        assert get_root_span(session_id="session") is new
        clear_root_span(session_id="session", expected_span=new)
        assert get_root_span(session_id="session") is None
    finally:
        if old.is_recording():
            old.end()
        if new.is_recording():
            new.end()
        reset_state()
        provider.shutdown()


def test_child_session_root_binding_is_context_local_and_inherited_by_tasks() -> None:
    provider, _ = _provider()
    tracer = provider.get_tracer("root-context-alias-test")
    root = tracer.start_span("root.team")
    other_root = tracer.start_span("root.other-team")
    try:
        set_root_span(root, session_id="team-session")

        async def child_lookup(span, child_session_id: str):
            async def task_lookup():
                return get_root_span(session_id=child_session_id)

            with bind_root_span_context(span, session_id=child_session_id):
                task = asyncio.create_task(task_lookup())
            return await task

        async def scenario():
            return await asyncio.gather(
                child_lookup(root, "team/workflow/avatar-a"),
                child_lookup(other_root, "team/workflow/avatar-b"),
            )

        assert asyncio.run(scenario()) == [root, other_root]
        assert get_root_span(session_id="team/workflow/avatar-a") is None
        assert get_root_span(session_id="team/workflow/avatar-b") is None
        assert get_root_span(session_id="team-session") is root
    finally:
        clear_root_span(session_id="team-session", expected_span=root)
        root.end()
        other_root.end()
        reset_state()
        provider.shutdown()


def test_flush_child_spans_preserves_registered_agent_root() -> None:
    """The safety flush must not end a single-agent root span as a child."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    tracker = ActiveSpanTracker()
    provider.add_span_processor(tracker)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("test.agent-root-flush")
    root = tracer.start_span("agent.agent.session", kind=SpanKind.SERVER)
    set_root_span(root, session_id="single-agent")
    child = tracer.start_span("tool.call", context=set_span_in_context(root))
    set_active_span_tracker(tracker)
    try:
        flush_child_spans()

        assert root.is_recording()
        assert not child.is_recording()
        assert not any(span.name == "agent.agent.session" for span in exporter.get_finished_spans())
        child_record = next(span for span in exporter.get_finished_spans() if span.name == "tool.call")
        assert child_record.status.status_code is StatusCode.UNSET
        assert child_record.attributes[OJ_SPAN_FORCED_CLOSE] is True
        assert child_record.attributes[OJ_SPAN_FORCED_CLOSE_REASON] == "trace_safety_flush"
        assert root.attributes[OJ_TRACE_FORCED_CLOSE] is True
    finally:
        if root.is_recording():
            root.end()
        clear_root_span(session_id="single-agent", expected_span=root)
        set_active_span_tracker(None)
        reset_state()
        provider.shutdown()


def test_cascade_marks_abandoned_llm_unset_and_surfaces_forced_root() -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    tracker = ActiveSpanTracker()
    provider.add_span_processor(tracker)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("test.agent-llm-cascade")
    root = tracer.start_span("agent.root", kind=SpanKind.SERVER)
    agent = tracer.start_span("agent.solo.step", context=set_span_in_context(root))
    llm = tracer.start_span("llm.call", context=set_span_in_context(agent))
    llm.set_attribute(GEN_AI_OPERATION_NAME, "chat")
    set_root_span(root, session_id="single-agent")
    set_current_agent_span(agent)
    set_active_span_tracker(tracker)
    try:
        assert cascade_close_children() == 1

        assert root.is_recording()
        assert agent.is_recording()
        assert not llm.is_recording()
        llm_record = next(span for span in exporter.get_finished_spans() if span.name == "llm.call")
        assert llm_record.status.status_code is StatusCode.UNSET
        assert llm_record.attributes[OJ_SPAN_FORCED_CLOSE] is True
        assert llm_record.attributes[OJ_SPAN_FORCED_CLOSE_REASON] == (
            "missing_llm_terminal_callback"
        )
        assert root.attributes[OJ_TRACE_FORCED_CLOSE] is True
    finally:
        if agent.is_recording():
            agent.end()
        if root.is_recording():
            root.end()
        clear_root_span(session_id="single-agent", expected_span=root)
        set_current_agent_span(None)
        set_active_span_tracker(None)
        reset_state()
        provider.shutdown()


def test_subagent_cascade_preserves_dispatching_parent_tool() -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("test.subagent-tool-cascade")
    root = tracer.start_span("agent.main", kind=SpanKind.SERVER)
    main_step = tracer.start_span("agent.main.step", context=set_span_in_context(root))
    dispatch_tool = tracer.start_span("tool.task_tool", context=set_span_in_context(main_step))
    subagent = tracer.start_span("agent.explore", context=set_span_in_context(dispatch_tool))
    leaked_child = tracer.start_span("tool.bash", context=set_span_in_context(subagent))
    push_tool_span("task_tool", dispatch_tool)
    push_tool_span("bash", leaked_child)
    set_current_agent_span(subagent)
    try:
        assert cascade_close_children() == 1

        assert dispatch_tool.is_recording()
        assert not leaked_child.is_recording()
        assert get_current_tool_span() is dispatch_tool
        leaked_record = next(
            span for span in exporter.get_finished_spans() if span.name == "tool.bash"
        )
        assert leaked_record.attributes[OJ_SPAN_FORCED_CLOSE_REASON] == (
            "missing_tool_terminal_callback"
        )
    finally:
        if subagent.is_recording():
            subagent.end()
        if dispatch_tool.is_recording():
            dispatch_tool.end()
        if main_step.is_recording():
            main_step.end()
        if root.is_recording():
            root.end()
        set_current_agent_span(None)
        reset_state()
        provider.shutdown()


def test_standalone_trajectory_reuses_only_a_live_owner_for_its_subject(caplog: pytest.LogCaptureFixture) -> None:
    provider, _ = _provider()
    parent = begin_trajectory_execution("standalone-session", "parent")
    span = provider.get_tracer(__name__).start_span(
        "child",
        attributes={GEN_AI_CONVERSATION_ID: parent.session_id, OJ_EXECUTION_SUBJECT_ID: "child"},
    )
    try:
        with bind_root_span_context(span, session_id=parent.session_id), trajectory_producer(parent):
            with standalone_trajectory_execution(parent.session_id):
                child = current_trajectory_execution()
                assert child is not None
                assert child.key == (parent.session_id, "child")
                with standalone_trajectory_execution(parent.session_id):
                    assert current_trajectory_execution() == child
                    assert next_trajectory_subject_position(session_id=child.session_id, subject_id="child")
            assert current_trajectory_execution() == parent

            owner = begin_trajectory_execution(*child.key)
            try:
                with standalone_trajectory_execution(parent.session_id):
                    assert current_trajectory_execution() is None
                    assert next_trajectory_subject_position(session_id=child.session_id, subject_id="child") is None
                    finish_trajectory_execution(owner)
                    assert next_trajectory_subject_position(session_id=child.session_id, subject_id="child") is None
            finally:
                finish_trajectory_execution(owner)
            assert "Trajectory window claim rejected" in caplog.text

            with trajectory_producer(child), standalone_trajectory_execution(parent.session_id):
                replacement = current_trajectory_execution()
                assert replacement is not None and replacement != child
                assert next_trajectory_subject_position(session_id=child.session_id, subject_id="child")
    finally:
        finish_trajectory_execution(parent)
        span.end()
        provider.shutdown()


@pytest.fixture
def tracked_spans():
    tracker = ActiveSpanTracker()
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(tracker)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    try:
        yield provider.get_tracer(__name__), tracker, exporter
    finally:
        reset_state()
        provider.shutdown()


def test_tracker_releases_recording_span_on_readable_end(tracked_spans) -> None:
    tracer, tracker, exporter = tracked_spans
    span = tracer.start_span("clean")
    assert tracker._spans_by_trace == {span.context.trace_id: {span.context.span_id: span}}
    span.end()

    (ended,) = exporter.get_finished_spans()
    assert isinstance(ended, ReadableSpan)
    assert ended is not span and ended.context == span.context
    assert tracker._spans_by_trace == {}


def test_tracker_releases_ended_children_while_root_is_open(tracked_spans) -> None:
    tracer, tracker, _ = tracked_spans
    root = tracer.start_span("root")
    children = []
    for _ in range(500):
        child = tracer.start_span("child", context=set_span_in_context(root))
        children.append(weakref.ref(child))
        child.end()
    del child
    gc.collect()
    assert all(ref() is None for ref in children)
    assert tracker._spans_by_trace == {root.context.trace_id: {root.context.span_id: root}}
    root.end()
    assert tracker._spans_by_trace == {}


def test_llm_end_releases_indexes_and_spares_retry(tracked_spans) -> None:
    tracer, tracker, _ = tracked_spans
    first = tracer.start_span("first")
    first.otel_llm_state = LlmSpanState(first, 0, call_id="call")
    tracker.register_llm_span("call", first)
    retry = tracer.start_span("retry")
    tracker.register_llm_span("call", retry)
    key = (retry.context.trace_id, retry.context.span_id)
    assert tracker._llm_call_ids_by_span == {key: "call"}
    first.end()
    with LlmCallScope("call"):
        assert tracker.peek_current_llm_span() is retry
    assert tracker._llm_call_ids_by_span == {key: "call"}
    retry.end()
    assert tracker._llm_spans_by_call_id == {}
    assert tracker._llm_call_ids_by_span == {}


def test_llm_rebinding_pop_and_state_fallback(tracked_spans) -> None:
    tracer, tracker, _ = tracked_spans
    span = tracer.start_span("chat")
    tracker.register_llm_span("original", span)
    tracker.register_llm_span("new", span)
    assert tracker._llm_spans_by_call_id == {"new": span}
    with LlmCallScope("new"):
        assert tracker.pop_current_llm_span() is span
    assert tracker._llm_call_ids_by_span == {}
    assert tracker._llm_spans_by_call_id == {}

    span.otel_llm_state = LlmSpanState(span, 0, call_id="fallback")
    tracker.register_llm_span("fallback", span)
    tracker._llm_call_ids_by_span.clear()
    span.end()
    assert tracker._llm_spans_by_call_id == {}


def test_llm_lookup_evicts_ended_span_without_end_callback(tracked_spans) -> None:
    tracer, _, _ = tracked_spans
    tracker = ActiveSpanTracker()
    span = tracer.start_span("detached")
    tracker.register_llm_span("call", span)
    span.end()
    with LlmCallScope("call"):
        assert tracker.peek_current_llm_span() is None
    assert tracker._llm_spans_by_call_id == {}
    assert tracker._llm_call_ids_by_span == {}


def test_nonrecording_span_is_never_indexed() -> None:
    tracker = ActiveSpanTracker()
    provider = TracerProvider(sampler=ALWAYS_OFF)
    provider.add_span_processor(tracker)
    try:
        span = provider.get_tracer(__name__).start_span("unsampled")
        assert not span.is_recording()
        tracker.register_llm_span("call", span)
        assert tracker._spans_by_trace == {}
        assert tracker._llm_spans_by_call_id == {}
        assert tracker._llm_call_ids_by_span == {}
    finally:
        provider.shutdown()


def test_empty_flush_and_spared_root_are_silent(tracked_spans, monkeypatch) -> None:
    tracer, tracker, exporter = tracked_spans
    logger = Mock()
    monkeypatch.setattr(span_context, "logger", logger)
    assert tracker.flush_all_spans() == 0
    assert tracker.flush_spans_for_trace(123) == 0
    root = tracer.start_span("host.root")
    set_root_span(root)
    assert tracker.flush_spans_for_trace(root.context.trace_id) == 0
    assert tracker.flush_all_spans() == 0
    assert tracker._spans_by_trace == {root.context.trace_id: {root.context.span_id: root}}
    assert root.is_recording()
    assert not exporter.get_finished_spans()
    logger.warning.assert_not_called()
    logger.info.assert_not_called()
    assert tracker.flush_all_spans(exclude_root_span=False) == 1
    assert not root.is_recording()


@pytest.mark.parametrize("per_trace", [False, True])
def test_explicit_flush_closes_only_recording_spans_child_first(tracked_spans, monkeypatch, per_trace) -> None:
    tracer, tracker, exporter = tracked_spans
    logger = Mock()
    monkeypatch.setattr(span_context, "logger", logger)
    root = tracer.start_span("host.root")
    set_root_span(root)
    tracer.start_span("clean", context=set_span_in_context(root)).end()
    child = tracer.start_span("orphan", context=set_span_in_context(root))
    tracker.register_llm_span("call", child)
    assert tracker.force_flush() is True
    assert child.is_recording() and root.is_recording()
    if per_trace:
        assert tracker.flush_spans_for_trace(root.context.trace_id, exclude_root_span=False) == 2
    else:
        assert tracker.flush_all_spans(exclude_root_span=False) == 2

    clean, orphan, parent = exporter.get_finished_spans()
    assert [clean.name, orphan.name, parent.name] == ["clean", "orphan", "host.root"]
    assert OJ_SPAN_FORCED_CLOSE not in clean.attributes
    assert orphan.status.status_code is StatusCode.UNSET
    assert orphan.attributes[OJ_SPAN_FORCED_CLOSE] is True
    reason = "trace_safety_flush" if per_trace else "provider_shutdown_flush"
    assert orphan.attributes[OJ_SPAN_FORCED_CLOSE_REASON] == reason
    assert parent.attributes[OJ_TRACE_FORCED_CLOSE] is True
    assert tracker._spans_by_trace == tracker._llm_spans_by_call_id == tracker._llm_call_ids_by_span == {}
    assert logger.warning.call_count == 2
    logger.info.assert_called_once()


def test_trace_flush_retains_exclusions_and_other_traces(tracked_spans) -> None:
    tracer, tracker, exporter = tracked_spans
    root = tracer.start_span("root")
    set_root_span(root)
    keep = tracer.start_span("keep", context=set_span_in_context(root))
    orphan = tracer.start_span("orphan", context=set_span_in_context(root))
    other = tracer.start_span("other")
    for span in (keep, orphan, other):
        tracker.register_llm_span(span.name, span)
    assert tracker.flush_spans_for_trace(root.context.trace_id, exclude_span_id=keep.context.span_id) == 1
    assert [span.name for span in exporter.get_finished_spans()] == ["orphan"]
    assert tracker._spans_by_trace == {
        root.context.trace_id: {root.context.span_id: root, keep.context.span_id: keep},
        other.context.trace_id: {other.context.span_id: other},
    }
    assert tracker._llm_spans_by_call_id == {"keep": keep, "other": other}
    assert tracker._llm_call_ids_by_span == {
        (span.context.trace_id, span.context.span_id): span.name for span in (keep, other)
    }
    for span in (keep, root, other):
        assert span.is_recording()
        span.end()
    assert tracker._spans_by_trace == {}


def _raising_logger() -> Mock:
    logger = Mock()
    for log in (logger.debug, logger.info, logger.warning):
        log.side_effect = ValueError("I/O operation on closed file.")
    return logger


def test_child_flush_reports_only_the_orphan_even_when_logging_fails(tracked_spans, monkeypatch) -> None:
    tracer, tracker, exporter = tracked_spans
    logger = _raising_logger()
    monkeypatch.setattr(span_context, "logger", logger)
    monkeypatch.setattr(span_context, "_active_span_tracker", tracker)
    root = tracer.start_span("root")
    set_root_span(root)
    tracer.start_span("clean", context=set_span_in_context(root)).end()
    tracer.start_span("orphan", context=set_span_in_context(root))

    assert flush_child_spans() == 1
    assert flush_child_spans() == 0
    logger.warning.assert_called_once()
    assert "ORPHAN" in logger.warning.call_args.args[0]
    clean, orphan = exporter.get_finished_spans()
    assert OJ_SPAN_FORCED_CLOSE not in clean.attributes
    assert orphan.attributes[OJ_SPAN_FORCED_CLOSE] is True
    assert root.is_recording() and root.attributes[OJ_TRACE_FORCED_CLOSE] is True
    root.end()
    assert tracker._spans_by_trace == {}


def test_runtime_shutdown_exports_orphans_despite_raising_logger(monkeypatch) -> None:
    runtime = ObservabilityRuntime()
    exporter = InMemorySpanExporter()
    downstream = Mock(spec=SpanProcessor)
    monkeypatch.setattr(trace, "set_tracer_provider", Mock())
    runtime.initialize(
        ObservabilityConfig(enabled=True, global_instrument_enable=False),
        span_exporter_override=exporter,
        additional_span_processors=(downstream,),
    )
    try:
        tracer = runtime.get_tracer(__name__)
        root = tracer.start_span("root")
        set_root_span(root)
        llm = tracer.start_span("chat", context=set_span_in_context(root))
        llm.otel_llm_state = LlmSpanState(llm, 0, call_id="call")
        runtime.get_tracker().register_llm_span("call", llm)
        logger = _raising_logger()
        monkeypatch.setattr(span_context, "logger", logger)
        runtime.shutdown()

        assert not llm.is_recording() and not root.is_recording()
        child, parent = exporter.get_finished_spans()
        assert [child.name, parent.name] == ["chat", "root"]
        assert child.attributes[OJ_SPAN_FORCED_CLOSE] is True
        assert child.attributes[OJ_SPAN_FORCED_CLOSE_REASON] == "provider_shutdown_flush"
        assert parent.attributes[OJ_TRACE_FORCED_CLOSE] is True
        assert logger.warning.call_count == 2
        logger.info.assert_called_once()
        assert downstream.on_end.call_count == 2
        downstream.shutdown.assert_called_once_with()
    finally:
        runtime.shutdown()
        reset_state()


def test_tracker_shutdown_is_silent_final_and_idempotent(tracked_spans, monkeypatch) -> None:
    tracer, tracker, exporter = tracked_spans
    root = tracer.start_span("root")
    set_root_span(root)
    child = tracer.start_span("orphan", context=set_span_in_context(root))
    tracker.register_llm_span("child", child)
    logger = _raising_logger()
    monkeypatch.setattr(span_context, "logger", logger)
    tracker.shutdown()
    late = tracer.start_span("late")
    tracker.register_llm_span("late", late)
    tracker.shutdown()

    assert tracker._shutdown and tracker._on_start_count == 2
    assert tracker._spans_by_trace == tracker._llm_spans_by_call_id == tracker._llm_call_ids_by_span == {}
    assert root.is_recording() and late.is_recording()
    assert root.attributes[OJ_TRACE_FORCED_CLOSE] is True
    assert not child.is_recording()
    (record,) = exporter.get_finished_spans()
    assert record.name == "orphan"
    assert record.attributes[OJ_SPAN_FORCED_CLOSE] is True
    assert record.attributes[OJ_SPAN_FORCED_CLOSE_REASON] == "provider_shutdown_flush"
    assert not logger.mock_calls
    late.end()
    root.end()


def test_tracker_isolates_end_failure_and_logs_outside_lock(tracked_spans, monkeypatch) -> None:
    tracer, tracker, exporter = tracked_spans
    healthy = tracer.start_span("healthy")
    broken = tracer.start_span("broken")
    tracker.register_llm_span("broken", broken)
    logger = Mock()
    lock_states = []
    for log in (logger.debug, logger.info, logger.warning):
        log.side_effect = lambda *args: lock_states.append(tracker._lock.locked())
    monkeypatch.setattr(span_context, "logger", logger)
    tracker._dump_state(force=True)
    with monkeypatch.context() as patch:
        patch.setattr(broken, "end", Mock(side_effect=RuntimeError("end failed")))
        assert tracker.flush_all_spans() == 1
    assert not healthy.is_recording()
    assert [span.name for span in exporter.get_finished_spans()] == ["healthy"]
    assert tracker._spans_by_trace == tracker._llm_spans_by_call_id == tracker._llm_call_ids_by_span == {}
    logger.debug.assert_called_once()
    logger.info.assert_called_once()
    assert logger.warning.called and not any(lock_states)
    broken.end()


def _block_span_end(monkeypatch, span) -> tuple[threading.Event, threading.Event]:
    ending, resume = threading.Event(), threading.Event()
    original_end = span.end

    def wait_for_resume() -> None:
        ending.set()
        if not resume.wait(timeout=5):
            raise TimeoutError("concurrent end did not finish")
        original_end()

    monkeypatch.setattr(span, "end", wait_for_resume)
    return ending, resume


def test_concurrent_end_during_trace_flush_releases_indexes(tracked_spans, monkeypatch) -> None:
    tracer, tracker, exporter = tracked_spans
    normal = tracer.start_span("normal")
    orphan = tracer.start_span("orphan", context=set_span_in_context(normal))
    other = tracer.start_span("other")
    tracker.register_llm_span("normal", normal)
    tracker.register_llm_span("orphan", orphan)
    ending, resume = _block_span_end(monkeypatch, orphan)
    results: list[int] = []
    worker = threading.Thread(
        target=lambda: results.append(tracker.flush_spans_for_trace(normal.context.trace_id)),
        daemon=True,
    )
    worker.start()
    try:
        assert ending.wait(timeout=5)
        assert not tracker._lock.locked()
        assert tracker._llm_spans_by_call_id == tracker._llm_call_ids_by_span == {}
        assert tracker._spans_by_trace == {other.context.trace_id: {other.context.span_id: other}}
        normal.end()
    finally:
        resume.set()
        worker.join(timeout=5)
    assert not worker.is_alive()
    assert results == [1]
    assert [(s.name, s.attributes.get(OJ_SPAN_FORCED_CLOSE)) for s in exporter.get_finished_spans()] == [
        ("normal", None), ("orphan", True),
    ]
    assert other.is_recording()
    other.end()
    assert tracker._spans_by_trace == {}


_EXIT_PROBE = """\
import sys

import pytest
from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from openjiuwen.core.common.logging.default.default_impl import DefaultLogger
from openjiuwen.extensions.observability import span_context
from openjiuwen.extensions.observability.semconv import OJ_SPAN_FORCED_CLOSE, OJ_SPAN_FORCED_CLOSE_REASON


@pytest.mark.parametrize("case", ["clean", "orphan"])
def test_exit(case):
    captured = sys.stdout
    span_context.logger = DefaultLogger("exit-probe", {"level": "INFO", "output": ["console"], "propagate": False})
    exporter = InMemorySpanExporter()

    class Downstream(SpanProcessor):
        def shutdown(self):
            print("downstream-shutdown", captured.closed)
            for span in exporter.get_finished_spans():
                print("exported-span", span.name, span.attributes.get(OJ_SPAN_FORCED_CLOSE),
                      span.attributes.get(OJ_SPAN_FORCED_CLOSE_REASON))

    provider = TracerProvider()
    provider.add_span_processor(span_context.ActiveSpanTracker())
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    provider.add_span_processor(Downstream())
    span = provider.get_tracer("exit-probe").start_span(case)
    if case == "clean":
        span.end()
    # Leave the provider's default atexit callback registered.
"""


@pytest.mark.parametrize("capture", ["sys", "fd"])
@pytest.mark.parametrize("case", ["clean", "orphan"])
def test_tracker_pytest_exit(tmp_path: Path, capture: str, case: str) -> None:
    probe = tmp_path / "test_exit.py"
    probe.write_text(_EXIT_PROBE, encoding="utf-8")
    # pytest runs serially by default when the optional xdist plugin is absent.
    serial = ["-n", "0"] if find_spec("xdist") is not None else []
    result = subprocess.run(
        [
            sys.executable, "-m", "pytest", *serial, f"--capture={capture}", "-p", "no:cacheprovider",
            "-o", "addopts=", "-q", f"{probe}::test_exit[{case}]",
        ],
        cwd=Path(__file__).resolve().parents[4],
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    for error in ("--- Logging error ---", "I/O operation on closed file", "Exception ignored in atexit callback"):
        assert error not in output, output
    assert "ActiveSpanTracker.flush_all_spans BEFORE" not in output
    assert "ORPHAN" not in output
    assert output.count("downstream-shutdown True") == 1, output
    assert output.count("exported-span") == 1, output
    expected = "clean None None" if case == "clean" else "orphan True provider_shutdown_flush"
    assert f"exported-span {expected}" in output, output
