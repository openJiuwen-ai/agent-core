# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from openjiuwen.core.foundation.llm import AssistantMessage, UserMessage
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.runner import Runner
from openjiuwen.core.runner.callback.events import LLMCallEvents
from openjiuwen.extensions.observability.config import ObservabilityConfig
from openjiuwen.extensions.observability.runtime import ObservabilityRuntime
from openjiuwen.extensions.observability.sequence_registry import materialize_stated_value
from openjiuwen.extensions.observability.semconv import (
    GEN_AI_OPERATION_NAME,
    OJ_EXECUTION_SUBJECT_ID,
    OJ_EXECUTION_SUBJECT_KIND,
    OJ_EXECUTION_SUBJECT_PARENT_ID,
    OJ_EXECUTION_SUBJECT_SESSION_ID,
    GEN_AI_INPUT_MESSAGES,
    GEN_AI_SYSTEM_INSTRUCTIONS,
    OJ_REQUEST_ID,
    OJ_RUN_ID,
    GEN_AI_CONVERSATION_ID,
    OJ_STEP_ID,
    OJ_STEP_NUMBER,
    OJ_TRAJECTORY_EVENT_ID,
    OJ_TRAJECTORY_EVENT_KIND,
    OJ_TRAJECTORY_PAYLOAD,
    OJ_TRAJECTORY_SCHEMA_VERSION,
    OJ_TRAJECTORY_SEQUENCE_EPOCH,
    OJ_TRAJECTORY_SUBJECT_ID,
    OJ_TRAJECTORY_SUBJECT_SEQUENCE,
    OJ_TURN_NUMBER,
)
from openjiuwen.extensions.observability.span_context import (
    clear_root_span,
    reset_state,
    set_root_span,
    set_current_agent_span,
)
from openjiuwen.harness.rails.interrupt.ask_user_rail import AskUserPayload, AskUserRail
from openjiuwen.harness.tools.ask_user import AskUserTool
from openjiuwen.extensions.observability.trajectory_events import (
    emit_compaction_window_commit,
    emit_context_window_commit,
    emit_native_trajectory_event,
)


def _attrs(span) -> dict:
    return dict(span.attributes or {})


def _payload(span) -> dict:
    return json.loads(_attrs(span)[OJ_TRAJECTORY_PAYLOAD])


@pytest.mark.asyncio
async def test_ask_user_records_requested_and_resolved_events_across_closed_spans() -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("ask-user-events-test")
    rail = AskUserRail()
    rail.tools = [AskUserTool()]
    card = rail.tools[0].card
    ctx = SimpleNamespace(
        agent=SimpleNamespace(ability_manager=SimpleNamespace(get=lambda _name: card)),
    )
    tool_call = ToolCall(
        id="call-ask-user",
        type="function",
        name="ask_user",
        arguments=json.dumps({"query": "Choose", "questions": []}),
        index=0,
    )
    attributes = {
        GEN_AI_CONVERSATION_ID: "ask-session",
        OJ_EXECUTION_SUBJECT_ID: "ask-subject",
        OJ_EXECUTION_SUBJECT_KIND: "team_leader",
        OJ_TURN_NUMBER: 2,
        OJ_STEP_NUMBER: 3,
    }
    requested_parent = tracer.start_span("agent.requested", attributes=attributes)
    set_current_agent_span(requested_parent)
    try:
        decision = await rail.resolve_interrupt(None, tool_call, None)
        rail._record_ask_user_event(ctx, tool_call, None, decision)
    finally:
        requested_parent.end()

    resolved_parent = tracer.start_span("agent.resolved", attributes=attributes)
    set_current_agent_span(resolved_parent)
    try:
        user_input = AskUserPayload(answers={"Choose": "Option A"})
        decision = await rail.resolve_interrupt(
            None,
            tool_call,
            user_input,
        )
        rail._record_ask_user_event(ctx, tool_call, user_input, decision)
    finally:
        resolved_parent.end()
        set_current_agent_span(None)
        provider.shutdown()
        reset_state()

    spans = exporter.get_finished_spans()
    assert len(spans) == 2
    requested_event = spans[0].events[0]
    resolved_event = spans[1].events[0]
    assert requested_event.name == "ask_user.requested"
    assert resolved_event.name == "ask_user.resolved"
    requested_payload = json.loads(dict(requested_event.attributes)[OJ_TRAJECTORY_PAYLOAD])
    resolved_payload = json.loads(dict(resolved_event.attributes)[OJ_TRAJECTORY_PAYLOAD])
    assert requested_payload["interaction_id"] == "call-ask-user"
    assert requested_payload["schema"]["name"] == "ask_user"
    assert requested_payload["status"] == "pending"
    assert resolved_payload["interaction_id"] == "call-ask-user"
    assert resolved_payload["answers"] == {"Choose": "Option A"}
    assert resolved_payload["outcome"] == "answered"
    assert resolved_payload["status"] == "completed"


@pytest.mark.asyncio
async def test_canonical_request_and_v2_event_survive_legacy_attribute_pressure() -> None:
    exporter = InMemorySpanExporter()
    runtime = ObservabilityRuntime()
    runtime.initialize(
        ObservabilityConfig(
            enabled=True,
            service_name="trajectory-pressure-test",
            exporter="otlp_grpc",
            max_attributes=40,
        ),
        span_exporter_override=InMemorySpanExporter(),
        additional_span_processors=(SimpleSpanProcessor(exporter),),
    )
    framework = Runner.callback_framework
    root = runtime.get_tracer("trajectory-pressure-test").start_span(
        "agent.root",
        attributes={
            GEN_AI_CONVERSATION_ID: "pressure-session",
            OJ_REQUEST_ID: "request-1",
            OJ_RUN_ID: "run-1",
            OJ_TURN_NUMBER: 3,
            OJ_STEP_NUMBER: 7,
            OJ_EXECUTION_SUBJECT_ID: "subject-pressure",
            OJ_EXECUTION_SUBJECT_KIND: "subagent",
            OJ_EXECUTION_SUBJECT_PARENT_ID: "main",
            OJ_EXECUTION_SUBJECT_SESSION_ID: "pressure-subsession",
        },
    )
    set_root_span(root, session_id="pressure-session")
    messages = [{"role": "system", "content": "system"}] + [
        {
            "message_id": f"message-{index}",
            "role": "user",
            "content": f"payload-{index}",
        }
        for index in range(110)
    ]
    try:
        await framework.trigger(
            LLMCallEvents.LLM_INVOKE_INPUT,
            messages=messages,
            model="fake",
        )
        await framework.trigger(LLMCallEvents.LLM_INPUT, messages=messages)
        events_before_llm_close = [
            span for span in exporter.get_finished_spans()
            if span.name == "context.window.commit"
        ]
        assert len(events_before_llm_close) == 1
        await framework.trigger(
            LLMCallEvents.LLM_INVOKE_OUTPUT,
            result=AssistantMessage(content="done", finish_reason="stop"),
        )
    finally:
        if root.is_recording():
            root.end()
        clear_root_span(session_id="pressure-session", expected_span=root)
        runtime.shutdown()
        reset_state()

    llm_span = next(
        span
        for span in exporter.get_finished_spans()
        if _attrs(span).get(GEN_AI_OPERATION_NAME) == "chat"
    )
    instructions = json.loads(materialize_stated_value(_attrs(llm_span)[GEN_AI_SYSTEM_INSTRUCTIONS]))
    history = json.loads(materialize_stated_value(_attrs(llm_span)[GEN_AI_INPUT_MESSAGES]))
    assert len(instructions) + len(history) == 111
    assert not any(key.startswith("gen_ai.prompt.") for key in _attrs(llm_span))

    event_span = next(
        span for span in exporter.get_finished_spans()
        if span.name == "context.window.commit"
    )
    attrs = _attrs(event_span)
    payload = _payload(event_span)
    assert attrs[OJ_TRAJECTORY_SCHEMA_VERSION] == "2"
    assert attrs[OJ_TRAJECTORY_EVENT_KIND] == "context.window.commit"
    assert len(attrs[OJ_TRAJECTORY_SEQUENCE_EPOCH]) == 32
    assert attrs[GEN_AI_CONVERSATION_ID] == "pressure-session"
    assert attrs[GEN_AI_CONVERSATION_ID] == "pressure-session"
    assert attrs[OJ_REQUEST_ID] == "request-1"
    assert attrs[OJ_RUN_ID] == "run-1"
    assert attrs[OJ_TURN_NUMBER] == 3
    assert attrs[OJ_STEP_NUMBER] == 7
    assert attrs[OJ_EXECUTION_SUBJECT_SESSION_ID] == "pressure-subsession"
    assert len(attrs[OJ_TRAJECTORY_EVENT_ID]) == 32
    assert payload["complete"] is True
    assert len(payload["messages"]) == 111
    assert payload["base_window_id"] is None
    assert payload["transition_kind"] == "epoch_baseline"
    assert payload["baseline_reason"] == "runtime_epoch_start"
    assert payload["delta"] == []


@pytest.mark.asyncio
async def test_core_occurrence_ids_and_request_system_slot_survive_provider_normalization() -> None:
    exporter = InMemorySpanExporter()
    runtime = ObservabilityRuntime()
    runtime.initialize(
        ObservabilityConfig(enabled=True, service_name="trajectory-identity-test", exporter="otlp_grpc"),
        span_exporter_override=InMemorySpanExporter(),
        additional_span_processors=(SimpleSpanProcessor(exporter),),
    )
    framework = Runner.callback_framework
    root = runtime.get_tracer("trajectory-identity-test").start_span(
        "agent.root",
        attributes={
            GEN_AI_CONVERSATION_ID: "identity-session",
            OJ_EXECUTION_SUBJECT_ID: "identity-subject",
        },
    )
    set_root_span(root, session_id="identity-session")

    async def request(system_content: str, *, provider_keeps_system: bool) -> None:
        core_messages = [
            {"role": "system", "content": system_content},
            UserMessage(content="same", metadata={"context_message_id": "context-a"}),
            UserMessage(content="same", metadata={"context_message_id": "context-b"}),
        ]
        provider_messages = [
            {"role": "system", "content": system_content},
            {"role": "user", "content": "same"},
            {"role": "user", "content": "same"},
        ]
        if not provider_keeps_system:
            provider_messages = provider_messages[1:]
        await framework.trigger(LLMCallEvents.LLM_INVOKE_INPUT, messages=core_messages, model="fake")
        await framework.trigger(LLMCallEvents.LLM_INPUT, messages=provider_messages)
        await framework.trigger(LLMCallEvents.LLM_INPUT, messages=provider_messages)
        await framework.trigger(
            LLMCallEvents.LLM_INVOKE_OUTPUT,
            result=AssistantMessage(content="done", finish_reason="stop"),
        )

    try:
        await request("system-v1", provider_keeps_system=True)
        await request("system-v2", provider_keeps_system=False)
    finally:
        if root.is_recording():
            root.end()
        clear_root_span(session_id="identity-session", expected_span=root)
        runtime.shutdown()
        reset_state()

    events = [span for span in exporter.get_finished_spans() if span.name == "context.window.commit"]
    assert len(events) == 2
    first, second = map(_payload, events)
    assert [message["message_id"] for message in first["messages"]] == [
        "openjiuwen:request-system-slot:0",
        "context-a",
        "context-b",
    ]
    # Only the baseline carries a complete window; a later commit states the
    # change against it and the reader applies that onto the chain it holds.
    assert "messages" not in second
    system_ops = [
        item for item in second["delta"]
        if item["message_id"] == "openjiuwen:request-system-slot:0"
    ]
    assert [item["op"] for item in system_ops] == ["replace"]


def test_context_window_delta_uses_occurrence_identity_and_preserves_history() -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("trajectory-delta-test")
    parent = tracer.start_span(
        "llm.call",
        attributes={
            GEN_AI_CONVERSATION_ID: "delta-session",
            OJ_EXECUTION_SUBJECT_ID: "subject-delta",
        },
    )
    try:
        first = [
            {"message_id": "a", "role": "user", "content": "same"},
            {"message_id": "b", "role": "user", "content": "same"},
            {"message_id": "c", "role": "tool", "content": "old"},
        ]
        second = [
            {"message_id": "b", "role": "user", "content": "same"},
            {"message_id": "a", "role": "user", "content": "same"},
            {"message_id": "c", "role": "tool", "content": "new"},
        ]
        third = [
            {"message_id": "b", "role": "user", "content": "same"},
            {"message_id": "c", "role": "tool", "content": "new"},
            {"message_id": "d", "role": "assistant", "content": "added"},
        ]
        emit_context_window_commit(
            tracer=tracer, llm_span=parent, messages=first, request_purpose="assistant"
        )
        emit_context_window_commit(
            tracer=tracer, llm_span=parent, messages=second, request_purpose="assistant"
        )
        emit_context_window_commit(
            tracer=tracer, llm_span=parent, messages=third, request_purpose="assistant"
        )
    finally:
        parent.end()
        provider.shutdown()
        reset_state()

    events = [span for span in exporter.get_finished_spans() if span.name == "context.window.commit"]
    assert [_attrs(span)[OJ_TRAJECTORY_SUBJECT_SEQUENCE] for span in events] == [1, 2, 3]
    payloads = [_payload(span) for span in events]
    assert [message["message_id"] for message in payloads[0]["messages"]] == ["a", "b", "c"]
    assert [message["content"] for message in payloads[0]["messages"][:2]] == ["same", "same"]
    assert payloads[0]["base_window_id"] is None
    assert payloads[0]["transition_kind"] == "epoch_baseline"
    assert payloads[0]["baseline_reason"] == "runtime_epoch_start"
    assert payloads[0]["delta"] == []
    assert payloads[1]["base_window_id"] == payloads[0]["window_id"]
    assert payloads[2]["base_window_id"] == payloads[1]["window_id"]
    second_ops = {(item["op"], item["message_id"]) for item in payloads[1]["delta"]}
    assert {("move", "a"), ("move", "b"), ("replace", "c")} <= second_ops
    third_ops = {(item["op"], item["message_id"]) for item in payloads[2]["delta"]}
    assert {("remove", "a"), ("move", "c"), ("insert", "d")} <= third_ops
    assert [message["message_id"] for message in payloads[0]["messages"]] == ["a", "b", "c"]


@pytest.mark.parametrize("purpose", ["compaction", "goal_assessment"])
def test_auxiliary_request_does_not_enter_the_conversation_chain(purpose: str) -> None:
    """A compaction summarizes the conversation; its prompt is not part of it.

    Committing one spliced a foreign window into the chain, so the next real
    turn's delta had to remove the whole summary prompt and restore the whole
    conversation -- a near-full window every time compaction ran.
    """
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("trajectory-compaction-chain-test")
    parent = tracer.start_span(
        "llm.call",
        attributes={
            GEN_AI_CONVERSATION_ID: "compaction-session",
            OJ_EXECUTION_SUBJECT_ID: "subject-compaction",
        },
    )
    try:
        turn_one = [
            {"message_id": "a", "role": "user", "content": "question"},
            {"message_id": "b", "role": "assistant", "content": "answer"},
        ]
        # What the model is asked during a compaction: a different prompt
        # about the conversation, sharing none of its message identities.
        summary_prompt = [
            {"message_id": "s1", "role": "system", "content": "Return plain text only."},
            {"message_id": "s2", "role": "user", "content": "Summarize the conversation."},
        ]
        turn_two = [
            {"message_id": "a", "role": "user", "content": "question"},
            {"message_id": "b", "role": "assistant", "content": "answer"},
            {"message_id": "c", "role": "user", "content": "follow up"},
        ]
        emit_context_window_commit(
            tracer=tracer, llm_span=parent, messages=turn_one, request_purpose="assistant"
        )
        skipped = emit_context_window_commit(
            tracer=tracer, llm_span=parent, messages=summary_prompt, request_purpose=purpose
        )
        emit_context_window_commit(
            tracer=tracer, llm_span=parent, messages=turn_two, request_purpose="assistant"
        )
    finally:
        parent.end()
        provider.shutdown()
        reset_state()

    assert skipped is None
    events = [span for span in exporter.get_finished_spans() if span.name == "context.window.commit"]
    # Two conversation turns committed; the compaction between them did not.
    assert [_attrs(span)[OJ_TRAJECTORY_SUBJECT_SEQUENCE] for span in events] == [1, 2]
    payloads = [_payload(span) for span in events]
    assert [message["message_id"] for message in payloads[0]["messages"]] == ["a", "b"]
    # The chain stayed on the conversation: turn two bases on turn one, and
    # its delta is the one message that was added, not a rebuilt window.
    assert payloads[1]["base_window_id"] == payloads[0]["window_id"]
    assert [(item["op"], item["message_id"]) for item in payloads[1]["delta"]] == [
        ("insert", "c"),
    ]
    committed = {
        message["message_id"]
        for payload in payloads
        for message in payload.get("messages", [])
    }
    assert committed.isdisjoint({"s1", "s2"})


def test_context_window_first_commit_after_epoch_rotation_is_a_full_baseline() -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("trajectory-epoch-baseline-test")
    parent = tracer.start_span(
        "llm.call",
        attributes={
            GEN_AI_CONVERSATION_ID: "baseline-session",
            OJ_EXECUTION_SUBJECT_ID: "baseline-subject",
        },
    )
    messages = [{
        "message_id": "stable-system",
        "role": "system",
        "content": "unchanged",
    }]
    try:
        emit_context_window_commit(
            tracer=tracer,
            llm_span=parent,
            messages=messages,
            request_purpose="assistant",
        )
        reset_state()
        emit_context_window_commit(
            tracer=tracer,
            llm_span=parent,
            messages=messages,
            request_purpose="assistant",
        )
    finally:
        parent.end()
        provider.shutdown()
        reset_state()

    events = [span for span in exporter.get_finished_spans() if span.name == "context.window.commit"]
    assert len(events) == 2
    assert len({_attrs(span)[OJ_TRAJECTORY_SEQUENCE_EPOCH] for span in events}) == 2
    for event in events:
        payload = _payload(event)
        assert payload["base_window_id"] is None
        assert payload["complete"] is True
        assert payload["transition_kind"] == "epoch_baseline"
        assert payload["baseline_reason"] == "runtime_epoch_start"
        assert payload["messages"] == messages
        assert payload["delta"] == []


def test_compaction_before_any_request_commits_a_baseline_with_its_correlation() -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("trajectory-baseline-compaction-test")
    parent = tracer.start_span(
        "agent.run",
        attributes={
            GEN_AI_CONVERSATION_ID: "baseline-compaction-session",
            OJ_EXECUTION_SUBJECT_ID: "baseline-compaction-subject",
        },
    )
    try:
        emit_compaction_window_commit(
            tracer=tracer,
            parent_span=parent,
            messages=[{"message_id": "summary", "role": "user", "content": "compacted"}],
            operation_id="operation-1",
            model_requests=[],
        )
    finally:
        parent.end()
        provider.shutdown()
        reset_state()

    event = next(span for span in exporter.get_finished_spans() if span.name == "context.window.commit")
    payload = _payload(event)
    assert payload["transition_kind"] == "epoch_baseline"
    assert payload["baseline_reason"] == "runtime_epoch_start"
    assert payload["correlation_kind"] == "compaction"
    assert payload["caused_by_operation_id"] == "operation-1"
    assert payload["input_window_id"] is None
    assert payload["output_window_id"] == payload["window_id"]
    assert payload["model_requests"] == []
    assert payload["request_purpose"] == "compaction"
    assert payload["delta"] == []


def test_compaction_commits_its_output_window_and_the_next_request_continues_from_it() -> None:
    """A compaction is a turn of its own; the window changes when it completes.

    The commit hangs off the live run span (the compaction's own model call
    has ended by then) and names that call through ``model_requests``. It
    keeps the previous window's request system slot, removes what the
    compaction dropped, inserts the summary, and the next real request is a
    plain delta on top of it -- not a rebuilt window and not a guess about
    which compaction it followed.
    """
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("trajectory-compaction-turn-test")
    attributes = {
        GEN_AI_CONVERSATION_ID: "compaction-turn-session",
        OJ_EXECUTION_SUBJECT_ID: "main",
    }
    system_slot = {
        "message_id": "openjiuwen:request-system-slot:0",
        "role": "system",
        "content": "rules",
    }
    try:
        before = tracer.start_span(
            "llm.call",
            attributes={**attributes, OJ_REQUEST_ID: "request-1", OJ_STEP_ID: "step-1"},
        )
        emit_context_window_commit(
            tracer=tracer,
            llm_span=before,
            messages=[
                system_slot,
                {"message_id": "m1", "role": "user", "content": "hello"},
                {"message_id": "m2", "role": "assistant", "content": "hi"},
                {"message_id": "m3", "role": "user", "content": "more"},
            ],
            request_purpose="assistant",
        )
        before.end()
        run = tracer.start_span("agent.run", attributes=attributes)
        emit_compaction_window_commit(
            tracer=tracer,
            parent_span=run,
            messages=[
                {"message_id": "summary", "role": "user", "content": "compacted"},
                {"message_id": "m3", "role": "user", "content": "more"},
            ],
            operation_id="manual-operation",
            model_requests=[{"request_id": "request-c", "inference_id": "inference-c"}],
        )
        run.end()
        after = tracer.start_span(
            "llm.call",
            attributes={**attributes, OJ_REQUEST_ID: "request-2", OJ_STEP_ID: "step-7"},
        )
        emit_context_window_commit(
            tracer=tracer,
            llm_span=after,
            messages=[
                system_slot,
                {"message_id": "summary", "role": "user", "content": "compacted"},
                {"message_id": "m3", "role": "user", "content": "more"},
                {"message_id": "m4", "role": "user", "content": "next"},
            ],
            request_purpose="assistant",
        )
        after.end()
    finally:
        provider.shutdown()
        reset_state()

    commits = [span for span in exporter.get_finished_spans() if span.name == "context.window.commit"]
    assert [_attrs(span)[OJ_TRAJECTORY_SUBJECT_SEQUENCE] for span in commits] == [1, 2, 3]
    first, compaction, following = (_payload(span) for span in commits)

    assert commits[1].parent.span_id == run.get_span_context().span_id
    assert compaction["transition_kind"] == "compaction"
    assert compaction["request_purpose"] == "compaction"
    assert compaction["caused_by_operation_id"] == "manual-operation"
    assert compaction["base_window_id"] == first["window_id"]
    assert compaction["input_window_id"] == first["window_id"]
    assert compaction["output_window_id"] == compaction["window_id"]
    assert compaction["model_requests"] == [{"request_id": "request-c", "inference_id": "inference-c"}]
    assert [(item["op"], item["message_id"]) for item in compaction["delta"]] == [
        ("remove", "m1"),
        ("remove", "m2"),
        ("insert", "summary"),
        ("move", "m3"),
    ]

    assert following["base_window_id"] == compaction["window_id"]
    assert "transition_kind" not in following
    assert [(item["op"], item["message_id"]) for item in following["delta"]] == [
        ("insert", "m4"),
    ]


def test_native_events_share_a_subject_epoch_and_keep_sequences_dense_across_traces() -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("trajectory-epoch-test")
    parents = [
        tracer.start_span(
            "agent.root",
            attributes={
                GEN_AI_CONVERSATION_ID: session_id,
                OJ_EXECUTION_SUBJECT_ID: subject_id,
            },
        )
        for session_id, subject_id in (
            ("shared-session", "subject-a"),
            ("shared-session", "subject-a"),
            ("other-session", "subject-b"),
        )
    ]
    try:
        emit_native_trajectory_event(
            tracer=tracer,
            parent_span=parents[0],
            event_kind="ask_user.requested",
            payload={"index": 1},
        )
        emit_native_trajectory_event(
            tracer=tracer,
            parent_span=parents[1],
            event_kind="ask_user.requested",
            payload={"index": 2},
        )
        emit_native_trajectory_event(
            tracer=tracer,
            parent_span=parents[2],
            event_kind="ask_user.requested",
            payload={"index": 3},
        )
    finally:
        for parent in parents:
            parent.end()
        provider.shutdown()
        reset_state()

    events = [span for span in exporter.get_finished_spans() if span.name == "ask_user.requested"]
    epochs = [_attrs(span)[OJ_TRAJECTORY_SEQUENCE_EPOCH] for span in events]
    assert epochs[0] == epochs[1]
    assert epochs[0] != epochs[2]
    assert [_attrs(span)[OJ_TRAJECTORY_SUBJECT_SEQUENCE] for span in events] == [1, 2, 1]


def test_reset_state_rotates_epoch_and_restarts_subject_sequence() -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("trajectory-epoch-reset-test")
    parent = tracer.start_span(
        "agent.root",
        attributes={
            GEN_AI_CONVERSATION_ID: "reset-session",
            OJ_EXECUTION_SUBJECT_ID: "reset-subject",
        },
    )
    try:
        emit_native_trajectory_event(
            tracer=tracer,
            parent_span=parent,
            event_kind="ask_user.requested",
            payload={},
        )
        reset_state()
        emit_native_trajectory_event(
            tracer=tracer,
            parent_span=parent,
            event_kind="ask_user.requested",
            payload={},
        )
    finally:
        parent.end()
        provider.shutdown()
        reset_state()

    before, after = [
        span for span in exporter.get_finished_spans() if span.name == "ask_user.requested"
    ]
    before_attrs = _attrs(before)
    after_attrs = _attrs(after)
    assert before_attrs[OJ_TRAJECTORY_SEQUENCE_EPOCH] != after_attrs[OJ_TRAJECTORY_SEQUENCE_EPOCH]
    assert before_attrs[OJ_TRAJECTORY_SUBJECT_SEQUENCE] == 1
    assert after_attrs[OJ_TRAJECTORY_SUBJECT_SEQUENCE] == 1


@pytest.mark.asyncio
async def test_concurrent_subjects_have_independent_sequence_and_window_state() -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("trajectory-concurrency-test")
    parents = {
        subject: tracer.start_span(
            "llm.call",
            attributes={
                GEN_AI_CONVERSATION_ID: "shared-session",
                OJ_EXECUTION_SUBJECT_ID: subject,
            },
        )
        for subject in ("subject-a", "subject-b")
    }

    async def emit(subject: str) -> None:
        for index in range(2):
            emit_context_window_commit(
                tracer=tracer,
                llm_span=parents[subject],
                messages=[{
                    "message_id": f"{subject}-{index}",
                    "role": "user",
                    "content": subject,
                }],
                request_purpose="assistant",
            )
            await asyncio.sleep(0)

    try:
        await asyncio.gather(emit("subject-a"), emit("subject-b"))
    finally:
        for parent in parents.values():
            parent.end()
        provider.shutdown()
        reset_state()

    grouped: dict[str, list] = {"subject-a": [], "subject-b": []}
    for span in exporter.get_finished_spans():
        attrs = _attrs(span)
        if attrs.get(OJ_TRAJECTORY_EVENT_KIND) == "context.window.commit":
            grouped[attrs[OJ_TRAJECTORY_SUBJECT_ID]].append(span)
    for subject, events in grouped.items():
        events.sort(key=lambda span: _attrs(span)[OJ_TRAJECTORY_SUBJECT_SEQUENCE])
        assert [_attrs(span)[OJ_TRAJECTORY_SUBJECT_SEQUENCE] for span in events] == [1, 2]
        first, second = map(_payload, events)
        assert first["base_window_id"] is None
        assert second["base_window_id"] == first["window_id"]
        # The baseline states the window; the follow-up states the change, and
        # both stay scoped to their own subject.
        assert all(message["content"] == subject for message in first["messages"])
        assert "messages" not in second
        assert all(
            operation["message"]["content"] == subject
            for operation in second["delta"]
            if "message" in operation
        )


def test_unknown_event_kind_is_refused_at_emit() -> None:
    provider = TracerProvider()
    tracer = provider.get_tracer("trajectory-unknown-kind-test")
    parent = tracer.start_span("agent.root")
    try:
        with pytest.raises(ValueError, match="unknown trajectory event kind"):
            emit_native_trajectory_event(
                tracer=tracer,
                parent_span=parent,
                event_kind="context.window.snapshot",
                payload={},
            )
    finally:
        parent.end()
        provider.shutdown()


def test_langfuse_only_span_is_not_a_native_v2_event() -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("langfuse-isolation-test")
    span = tracer.start_span(
        "legacy.langfuse",
        attributes={"langfuse.observation.input": "legacy"},
    )
    span.end()
    provider.shutdown()
    attrs = _attrs(exporter.get_finished_spans()[0])
    assert OJ_TRAJECTORY_SCHEMA_VERSION not in attrs
    assert OJ_TRAJECTORY_EVENT_KIND not in attrs
    assert OJ_TRAJECTORY_PAYLOAD not in attrs


@pytest.mark.asyncio
async def test_goal_assessment_is_recorded_without_advancing_its_owner_window() -> None:
    from openjiuwen.core.foundation.llm.call_scope import llm_observation_scope
    from openjiuwen.extensions.observability.semconv import (
        OJ_GOAL_ID, OJ_GOAL_ATTEMPT_NUMBER, OJ_GOAL_ASSESSMENT_ID, OJ_REQUEST_PURPOSE,
    )
    exporter = InMemorySpanExporter()
    local = InMemorySpanExporter()
    runtime = ObservabilityRuntime()
    runtime.initialize(
        ObservabilityConfig(enabled=True, service_name="goal-assessment-test", exporter="otlp_grpc"),
        span_exporter_override=exporter,
        additional_span_processors=(SimpleSpanProcessor(local),),
    )
    root = runtime.get_tracer("goal-test").start_span("owner", attributes={
        GEN_AI_CONVERSATION_ID: "assessment-session", OJ_EXECUTION_SUBJECT_ID: "leader",
        OJ_EXECUTION_SUBJECT_KIND: "team_leader", OJ_TURN_NUMBER: 6,
    })
    set_root_span(root, session_id="assessment-session")
    facts = {OJ_GOAL_ID: "g1", OJ_GOAL_ATTEMPT_NUMBER: 2, OJ_GOAL_ASSESSMENT_ID: "assessment-1"}
    framework = Runner.callback_framework
    try:
        with llm_observation_scope("goal_assessment", attributes=facts):
            await framework.trigger(LLMCallEvents.LLM_INVOKE_INPUT, messages=[{"role": "user", "content": "judge"}])
            await framework.trigger(LLMCallEvents.LLM_INPUT, messages=[{"role": "user", "content": "judge"}])
            await framework.trigger(LLMCallEvents.LLM_INVOKE_OUTPUT, result=AssistantMessage(content='{"status":"continue"}'))
        await framework.trigger(LLMCallEvents.LLM_INVOKE_INPUT, messages=[{"role": "user", "content": "continue work"}])
        await framework.trigger(LLMCallEvents.LLM_INPUT, messages=[{"role": "user", "content": "continue work"}])
        await framework.trigger(LLMCallEvents.LLM_INVOKE_OUTPUT, result=AssistantMessage(content="done"))
    finally:
        root.end()
        clear_root_span(session_id="assessment-session", expected_span=root)
        runtime.shutdown()
        reset_state()
    calls = [s for s in exporter.get_finished_spans() if _attrs(s).get(GEN_AI_OPERATION_NAME) == "chat"]
    assert len(calls) == 2
    assessment = next(s for s in calls if _attrs(s)[OJ_REQUEST_PURPOSE] == "goal_assessment")
    assert all(_attrs(assessment)[k] == v for k, v in facts.items())
    assert _attrs(assessment)[OJ_EXECUTION_SUBJECT_ID] == "leader"
    assert "judge" in _attrs(assessment)[GEN_AI_INPUT_MESSAGES]
    commits = [s for s in local.get_finished_spans() if s.name == "context.window.commit"]
    assert len(commits) == 1
    assert _payload(commits[0])["base_window_id"] is None
    assert "continue work" in json.dumps(_payload(commits[0]))
    assert "judge" not in json.dumps(_payload(commits[0]))
