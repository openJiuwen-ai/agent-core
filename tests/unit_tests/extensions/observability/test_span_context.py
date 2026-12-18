# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from __future__ import annotations

import asyncio
from contextvars import Context

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode, set_span_in_context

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
