# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""End-to-end style tests for the agent_teams observability subsystem.

We exercise the three injection points (Callback handler, Monitor
handler, Rail) against a real ``Runner.callback_framework`` and assert
on the spans collected by ``InMemorySpanExporter``. We avoid spinning
up an actual Team or DeepAgent; that would require fakes for storage,
messager, model client and worktree, and would not change what we are
trying to verify (the OTel span tree shape).
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Iterator
from unittest.mock import MagicMock

import pytest
from opentelemetry.sdk.trace import ReadableSpan, SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind

from openjiuwen.agent_teams.observability import (
    ObservabilityConfig,
    ObservabilityRail,
    TeamObservabilityRail,
    init_observability,
    shutdown_observability,
)
from openjiuwen.harness.observability.rail import AgentObservabilityRail
from openjiuwen.agent_teams.observability.monitor_handler import OtelTeamMonitorHandler
from openjiuwen.extensions.observability.semconv import (
    AT_AGENT_ID,
    AT_AGENT_OUTPUT,
    AT_MEMBER_NAME,
    AT_PLAN_APPROVED,
    AT_TASK_STATUS,
    GEN_AI_REQUEST_MESSAGE_COUNT,
    GEN_AI_REQUEST_MESSAGE_COUNT_PREFIX,
    LANGFUSE_OBSERVATION_INPUT,
    LANGFUSE_OBSERVATION_OUTPUT,
)
from openjiuwen.agent_teams.schema.events import (
    BroadcastEvent,
    EventMessage,
    MemberSpawnedEvent,
    MemberStatusChangedEvent,
    MessageEvent,
    TaskCompletedEvent,
    TaskCreatedEvent,
    TaskPlanRequestEvent,
    TaskPlanResponseEvent,
    TeamCleanedEvent,
    TeamCreatedEvent,
)
from openjiuwen.agent_teams.schema.status import TaskStatus
from openjiuwen.core.runner import Runner
from openjiuwen.core.runner.callback.events import (
    AgentEvents,
    LLMCallEvents,
    ToolCallEvents,
)


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------


@dataclass
class _FakeUsage:
    """Mirror UsageMetadata fields used by the handler."""

    input_tokens: int = 12
    output_tokens: int = 7
    total_tokens: int = 19
    cache_read_tokens: int | None = None
    reasoning_tokens: int = 0
    model_name: str = "fake-llm-1"


class _FakeAssistantMessage:
    """Stand-in for ``AssistantMessage`` returned by the model client.

    We expose only the attributes the OTel handler reads (``content``,
    ``reasoning_content``, ``finish_reason``, ``usage_metadata``, ``tool_calls``). Using
    a hand-rolled class avoids dragging in the full Pydantic model and
    its tool_call validator.
    """

    def __init__(
        self,
        content: str,
        *,
        reasoning_content: str = "",
        finish_reason: str = "stop",
        tool_calls: list[Any] | None = None,
        usage: _FakeUsage | None = None,
    ) -> None:
        self.content = content
        self.reasoning_content = reasoning_content
        self.finish_reason = finish_reason
        self.tool_calls = tool_calls
        self.usage_metadata = usage or _FakeUsage()


class _FakeChunk:
    """Stand-in for one streaming AssistantMessageChunk."""

    def __init__(self, content: str = "", *, reasoning_content: str = "", finish_reason: str | None = None) -> None:
        self.content = content
        self.reasoning_content = reasoning_content
        self.finish_reason = finish_reason


@pytest.fixture
def in_memory_exporter() -> Iterator[InMemorySpanExporter]:
    """Per-test fresh exporter; tear down observability between cases."""
    exporter = InMemorySpanExporter()
    init_observability(
        ObservabilityConfig(
            enabled=True,
            service_name="openjiuwen-test",
            sample_rate=1.0,
        ),
        span_exporter_override=exporter,
    )
    yield exporter
    shutdown_observability()



class _TeamRails:
    """The two rails a team member mounts, fired in their production order.

    Team tracing is a pair: ``TeamObservabilityRail`` contributes the
    ``agentteam.*`` block (higher priority, so it runs first and the
    contribution is parked before the span exists) and
    ``AgentObservabilityRail`` owns the agent span itself. Tests drive the
    hooks directly, so they need the same ordering the callback framework
    would apply.
    """

    def __init__(self) -> None:
        self.team = TeamObservabilityRail()
        self.agent = AgentObservabilityRail()

    async def before_task_iteration(self, ctx: Any) -> None:
        await self.team.before_task_iteration(ctx)
        await self.agent.before_task_iteration(ctx)

    async def after_task_iteration(self, ctx: Any) -> None:
        await self.team.after_task_iteration(ctx)
        await self.agent.after_task_iteration(ctx)

    async def before_invoke(self, ctx: Any) -> None:
        await self.team.before_invoke(ctx)
        await self.agent.before_invoke(ctx)

    async def after_invoke(self, ctx: Any) -> None:
        await self.agent.after_invoke(ctx)


def _spans_by_name(exporter: InMemorySpanExporter, name: str) -> list[Any]:
    """Return all finished spans matching the given name."""
    return [s for s in exporter.get_finished_spans() if s.name == name]


def _attr(span: Any, key: str, default: Any = None) -> Any:
    """Look up a span attribute, defaulting if absent."""
    attrs = dict(span.attributes or {})
    return attrs.get(key, default)


def _prompt_messages(span: Any) -> list[dict[str, Any]]:
    """Flatten the standard GenAI input attributes into ordered messages.

    Instrumentation writes one structured value per attribute; the indexed
    per-message view is derived for Langfuse at export, not recorded here.
    """
    messages: list[dict[str, Any]] = []
    raw_system = _attr(span, "gen_ai.system_instructions")
    if raw_system:
        text = "\n".join(
            part.get("content", "")
            for part in json.loads(raw_system)
            if isinstance(part, dict) and part.get("content")
        )
        if text:
            messages.append({"role": "system", "content": text})
    raw_input = _attr(span, "gen_ai.input.messages")
    for message in json.loads(raw_input) if raw_input else []:
        flat = {key: value for key, value in message.items() if key != "parts"}
        parts = message.get("parts", [])
        flat.setdefault("content", "\n".join(
            part.get("content", "")
            for part in parts
            if isinstance(part, dict) and part.get("content")
        ))
        tool_calls = [
            {key: value for key, value in part.items() if key != "type"}
            for part in parts
            if isinstance(part, dict) and part.get("type") == "tool_call"
        ]
        if tool_calls:
            flat["tool_calls"] = tool_calls
        messages.append(flat)
    return messages


def _completion_text(span: Any) -> str:
    """Read the assistant text out of the standard output attribute."""
    raw = _attr(span, "gen_ai.output.messages")
    if not raw:
        return ""
    messages = json.loads(raw)
    if not messages:
        return ""
    first = messages[0]
    if isinstance(first.get("content"), str):
        return first["content"]
    return "\n".join(
        part.get("content", "")
        for part in first.get("parts", [])
        if isinstance(part, dict) and part.get("content")
    )


def _create_team_span(team_name: str) -> Any:
    """Create a team span, simulating what Runner._maybe_attach_observability does.

    v18: Team span creation moved from callback_handler to runner.
    UTs that directly trigger AGENT_INVOKE_INPUT must create the team
    span first, just like the runner does before calling agent.invoke/stream.
    """
    from openjiuwen.agent_teams.observability.span_context import get_or_create_team_span
    from openjiuwen.agent_teams.observability.setup import get_tracer
    return get_or_create_team_span(team_name, get_tracer("openjiuwen.agent_teams.observability"))


class _RecordingProcessor(SpanProcessor):
    def __init__(self, events: list[str] | None = None) -> None:
        self.spans: list[ReadableSpan] = []
        self.events = events

    def on_end(self, span: ReadableSpan) -> None:
        self.spans.append(span)
        if self.events is not None:
            self.events.append("extra")


def test_setup_forwards_additional_processor_to_runtime() -> None:
    from openjiuwen.agent_teams.observability.setup import get_tracer

    exporter = InMemorySpanExporter()
    config = ObservabilityConfig(enabled=True, service_name="processor-test", sample_rate=1.0)
    processor = _RecordingProcessor()
    try:
        init_observability(config, span_exporter_override=exporter)
        init_observability(config, additional_span_processors=(processor, processor))

        tracer = get_tracer("processor-test")
        with tracer.start_as_current_span("captured"):
            pass

        assert [span.name for span in processor.spans] == ["captured"]
        assert [span.name for span in exporter.get_finished_spans()] == ["captured"]
    finally:
        shutdown_observability()


def test_legacy_api_uses_external_provider_without_shutting_it_down() -> None:
    """The Team facade keeps Jiuwen's externally-owned provider contract."""
    from openjiuwen.agent_teams.observability import get_tracer

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    try:
        init_observability(
            ObservabilityConfig(enabled=True, service_name="external-provider-test"),
            tracer_provider_override=provider,
        )
        core_span = get_tracer("openjiuwen.agent_teams.observability.test").start_span(
            "agentcore.span"
        )
        core_span.end()
        shutdown_observability()

        caller_span = provider.get_tracer("jiuwenswarm.caller").start_span("caller.still.active")
        assert caller_span.is_recording()
        caller_span.end()
        assert [span.name for span in exporter.get_finished_spans()] == [
            "agentcore.span",
            "caller.still.active",
        ]
    finally:
        shutdown_observability()
        provider.shutdown()


def test_team_initialization_failure_keeps_external_provider_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A later Team setup failure must not close the borrowed provider."""
    import openjiuwen.agent_teams.observability.setup as team_setup

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(
        team_setup,
        "OtelTeamMonitorHandler",
        MagicMock(side_effect=RuntimeError("monitor initialization failed")),
    )
    try:
        with pytest.raises(RuntimeError, match="monitor initialization failed"):
            team_setup.init_observability(
                ObservabilityConfig(enabled=True, service_name="team-rollback-test"),
                tracer_provider_override=provider,
            )

        caller_span = provider.get_tracer("host.after.team.rollback").start_span("still.active")
        caller_span.end()
        assert [span.name for span in exporter.get_finished_spans()] == ["still.active"]
    finally:
        team_setup.shutdown_observability()
        provider.shutdown()


@pytest.mark.asyncio
async def test_legacy_abort_current_llm_span_closes_once(
    in_memory_exporter: InMemorySpanExporter,
) -> None:
    """A consumer can settle the Core-owned current LLM span exactly once."""
    from openjiuwen.agent_teams.observability import abort_current_llm_span
    from openjiuwen.agent_teams.observability.span_context import get_current_llm_span
    from opentelemetry.trace import StatusCode

    _create_team_span("abort-test")
    await Runner.callback_framework.trigger(
        LLMCallEvents.LLM_INVOKE_INPUT,
        messages=[{"role": "user", "content": "cancel me"}],
        model="fake-llm-1",
    )

    error = asyncio.CancelledError("cancelled")
    assert abort_current_llm_span(error) is True
    assert abort_current_llm_span(error) is False
    assert get_current_llm_span() is None

    spans = _spans_by_name(in_memory_exporter, "llm.call")
    assert len(spans) == 1
    assert spans[0].status.status_code is StatusCode.ERROR
    assert "cancelled" in (spans[0].status.description or "")


def test_callback_wiring_failure_rolls_back_runtime_and_team_state(monkeypatch: Any) -> None:
    import openjiuwen.agent_teams.observability.setup as setup
    from openjiuwen.extensions.observability.span_context import get_active_span_tracker

    monkeypatch.setattr(
        setup._runtime,
        "_register_callbacks",
        MagicMock(side_effect=RuntimeError("callback wiring failed")),
    )
    with pytest.raises(RuntimeError, match="callback wiring failed"):
        init_observability(
            ObservabilityConfig(enabled=True, service_name="rollback-test"),
            span_exporter_override=InMemorySpanExporter(),
        )

    assert not setup.is_initialized()
    assert setup.get_config() is None
    assert get_active_span_tracker() is None
    shutdown_observability()


def test_initialization_commit_failure_clears_published_state(monkeypatch: Any) -> None:
    import openjiuwen.agent_teams.observability.setup as setup
    from openjiuwen.extensions.observability.span_context import get_active_span_tracker

    monkeypatch.setattr(
        setup,
        "OtelTeamMonitorHandler",
        MagicMock(side_effect=RuntimeError("monitor commit failed")),
    )
    with pytest.raises(RuntimeError, match="monitor commit failed"):
        init_observability(
            ObservabilityConfig(enabled=True, service_name="commit-rollback-test"),
            span_exporter_override=InMemorySpanExporter(),
        )

    assert not setup.is_initialized()
    assert setup.get_config() is None
    assert get_active_span_tracker() is None
    shutdown_observability()


def test_recursive_initialization_is_rejected_and_rolled_back(monkeypatch: Any) -> None:
    import openjiuwen.agent_teams.observability.setup as setup

    config = ObservabilityConfig(enabled=True, service_name="recursive-init-test")

    def reenter_initialization(callbacks: Any) -> list[Any]:
        del callbacks
        init_observability(config, span_exporter_override=InMemorySpanExporter())
        return []

    monkeypatch.setattr(setup._runtime, "_register_callbacks", reenter_initialization)
    with pytest.raises(RuntimeError, match="already in progress"):
        init_observability(config, span_exporter_override=InMemorySpanExporter())

    assert not setup.is_initialized()
    assert setup.get_config() is None
    assert not setup._initializing
    shutdown_observability()
# ---------------------------------------------------------------------------
# Callback handler: LLM streaming + reasoning + TTFT
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_streaming_llm_call_records_ttft_and_reasoning(
    in_memory_exporter: InMemorySpanExporter,
) -> None:
    """Streaming LLM produces one llm.call span with TTFT and a reasoning child."""
    fw = Runner.callback_framework

    # Team span is required as parent for LLM spans.
    _create_team_span("test_team")

    messages = [
        {"role": "system", "content": "You are a friendly helper."},
        {"role": "user", "content": "Compute 6 * 7."},
    ]

    await fw.trigger(
        LLMCallEvents.LLM_STREAM_INPUT,
        messages=messages,
        temperature=0.5,
        top_p=0.9,
        max_tokens=512,
        model="fake-llm-1",
    )

    # Streaming chunks: first two carry reasoning deltas, then content.
    for rc in ("Six times ", "seven equals forty-two."):
        await fw.trigger(
            LLMCallEvents.LLM_STREAM_OUTPUT,
            messages=messages,
            result=_FakeChunk(reasoning_content=rc),
        )
        # Spread reasoning chunks so first/last monotonic timestamps differ,
        # otherwise the measured reasoning interval is 0.
        await asyncio.sleep(0.01)
    # Content chunks; the last one carries finish_reason, matching real
    # OpenAI streaming where only the final chunk includes it. finish_reason
    # is recorded from the chunk stream, not from the LLM_OUTPUT trigger.
    for i, delta in enumerate(("4", "2")):
        await fw.trigger(
            LLMCallEvents.LLM_STREAM_OUTPUT,
            messages=messages,
            result=_FakeChunk(content=delta, finish_reason="stop" if i == 1 else None),
        )

    final = _FakeAssistantMessage(
        content="42",
        reasoning_content="Six times seven equals forty-two.",
        finish_reason="stop",
        usage=_FakeUsage(reasoning_tokens=5, cache_read_tokens=2),
    )
    # Mirror the real streaming trigger (openai_model_client): response is the
    # content string, usage is the metadata object, passed separately. The
    # trigger does NOT carry finish_reason; content must never be mistaken for
    # one. Earlier the handler re-derived usage from `response` via getattr,
    # which returned None for a string and silently dropped reasoning_tokens
    # from the reasoning span — a regression this test must guard against.
    await fw.trigger(
        LLMCallEvents.LLM_OUTPUT,
        messages=messages,
        response=final.content,
        reasoning_content=final.reasoning_content,
        usage=final.usage_metadata,
    )

    llm_spans = _spans_by_name(in_memory_exporter, "llm.call")
    assert llm_spans, "no llm.call span captured"
    span = llm_spans[0]

    assert _attr(span, "gen_ai.system") == "openjiuwen-test"
    assert _attr(span, "gen_ai.request.model") == "fake-llm-1"
    assert _attr(span, "gen_ai.request.temperature") == 0.5
    # Cached prompt and reasoning tokens are subsets of the provider's prompt /
    # completion counts. On the langfuse backend (this fixture's default) every
    # usage key is an additive category, so the subsets are carved out of their
    # parent: 12 prompt = 10 fresh + 2 cached, 7 completion = 2 visible +
    # 5 reasoning, and the four still add up to the reported 19.
    assert _attr(span, "gen_ai.usage.prompt_tokens") == 10
    assert _attr(span, "gen_ai.usage.completion_tokens") == 2
    assert _attr(span, "gen_ai.usage.total_tokens") == 19
    assert _attr(span, "gen_ai.usage.cache_read.input_tokens") == 2
    assert _attr(span, "gen_ai.usage.reasoning_tokens") == 5
    assert (
        _attr(span, "gen_ai.usage.prompt_tokens")
        + _attr(span, "gen_ai.usage.completion_tokens")
        + _attr(span, "gen_ai.usage.cache_read.input_tokens")
        + _attr(span, "gen_ai.usage.reasoning_tokens")
    ) == _attr(span, "gen_ai.usage.total_tokens")

    ttft = _attr(span, "gen_ai.response.time_to_first_token_ms")
    assert ttft is not None and ttft >= 0.0, "TTFT must be recorded on the LLM span"

    assert "Compute 6 * 7" in _prompt_messages(span)[1]["content"]
    assert _completion_text(span) == "42"
    assert _attr(span, "gen_ai.response.finish_reason") == "stop"

    reasoning_spans = _spans_by_name(in_memory_exporter, "llm.reasoning")
    assert reasoning_spans, "no llm.reasoning child span emitted"
    rs = reasoning_spans[0]
    # Content comes from the trigger's reasoning_content (the business-layer
    # assembled text), not from the collector stitching chunk deltas.
    assert _completion_text(rs) == "Six times seven equals forty-two."
    assert _attr(rs, "langfuse.observation.input") == "llm reasoning"
    assert rs.parent is not None and rs.parent.span_id == span.context.span_id
    # Reasoning duration is measured from the chunk stream (first..last reasoning
    # chunk); non-zero because the two reasoning deltas are stamped at different times.
    rdur = _attr(rs, "gen_ai.reasoning.duration_ms")
    assert rdur is not None and rdur > 0.0, "reasoning duration_ms must be recorded and > 0"
    # The span's own start/end must reflect the measured interval — Langfuse UI
    # shows span duration, not the attribute. Guard against the prior regression
    # where start==end (duration 0) despite the attribute being set.
    span_dur_ms = (rs.end_time - rs.start_time) / 1e6
    assert span_dur_ms > 0, f"reasoning span duration must be > 0, got {span_dur_ms}"
    assert abs(span_dur_ms - rdur) < 1.0, f"span dur {span_dur_ms} != attr {rdur}"
    # reasoning_tokens mirrored onto the reasoning span (read from usage, not computed).
    assert _attr(rs, "gen_ai.usage.reasoning_tokens") == 5


@pytest.mark.asyncio
async def test_streaming_llm_call_closes_through_team_span_accessor_across_context(
    in_memory_exporter: InMemorySpanExporter,
) -> None:
    """A root-span fallback must support streaming callbacks in another context."""
    from openjiuwen.extensions.observability import span_context

    team_span = _create_team_span("test_team")
    fw = Runner.callback_framework
    messages = [{"role": "user", "content": "hello"}]

    await fw.trigger(
        LLMCallEvents.LLM_STREAM_INPUT,
        messages=messages,
        model="fake-llm-1",
    )

    # JiuwenClaw opens the root span in the request task, while its long-lived
    # DeepAgent executes the round in another task that cannot see this
    # ContextVar. The product adapter supplies the same root through the public
    # accessor, so every callback phase must resolve through that accessor.
    span_context.clear_root_span(expected_span=team_span)
    span_context.set_ambient_root_span(team_span)

    await fw.trigger(
        LLMCallEvents.LLM_STREAM_OUTPUT,
        messages=messages,
        result=_FakeChunk(content="hello", finish_reason="stop"),
    )
    await fw.trigger(
        LLMCallEvents.LLM_OUTPUT,
        messages=messages,
        response="hello",
        usage=_FakeUsage(),
    )

    llm_spans = _spans_by_name(in_memory_exporter, "llm.call")
    assert len(llm_spans) == 1
    assert _completion_text(llm_spans[0]) == "hello"

    team_span.end()
    span_context.clear_ambient_root_span()


@pytest.mark.asyncio
async def test_the_recorded_span_carries_one_shape_whatever_the_backend(
    in_memory_exporter: InMemorySpanExporter,
) -> None:
    """Instrumentation is backend-agnostic; Langfuse's view is derived at export."""
    fw = Runner.callback_framework
    _create_team_span("test_team")

    messages = [{"role": "user", "content": "test question"}]
    await fw.trigger(
        LLMCallEvents.LLM_INVOKE_INPUT,
        messages=messages,
        model="fake-llm-1",
    )
    final = _FakeAssistantMessage(content="test answer", usage=_FakeUsage())
    await fw.trigger(
        LLMCallEvents.LLM_OUTPUT,
        messages=messages,
        response=final.content,
        usage=final.usage_metadata,
    )

    span = _spans_by_name(in_memory_exporter, "llm.call")[0]
    assert _prompt_messages(span)[0]["content"] == "test question"
    assert _completion_text(span) == "test answer"
    # The prefixed mirror is gone entirely: Langfuse's view is derived from
    # the standard attributes at export, never recorded alongside them.
    assert not [
        key for key in dict(span.attributes or {})
        if key.startswith(("langfuse.gen_ai.prompt.", "langfuse.gen_ai.completion."))
    ]


@pytest.mark.asyncio
async def test_streaming_content_not_mistaken_for_finish_reason(
    in_memory_exporter: InMemorySpanExporter,
) -> None:
    """Streaming content string must never be recorded as finish_reason.

    The LLM_OUTPUT trigger carries the final content as `response` and does
    not pass `finish_reason`. If no chunk in the stream carried one either,
    finish_reason must stay unset rather than being filled from the content.
    """
    fw = Runner.callback_framework
    _create_team_span("test_team")

    messages = [{"role": "user", "content": "hi"}]
    await fw.trigger(
        LLMCallEvents.LLM_STREAM_INPUT,
        messages=messages,
        model="fake-llm-1",
    )
    # Chunks without finish_reason — simulates a provider whose final chunk
    # omits it. Content is a short string that must not leak into finish_reason.
    await fw.trigger(
        LLMCallEvents.LLM_STREAM_OUTPUT,
        messages=messages,
        result=_FakeChunk(content="hello"),
    )
    await fw.trigger(
        LLMCallEvents.LLM_OUTPUT,
        messages=messages,
        response="hello",
        usage=_FakeUsage(),
    )

    span = _spans_by_name(in_memory_exporter, "llm.call")[0]
    finish_reason = _attr(span, "gen_ai.response.finish_reason")
    assert finish_reason != "hello", "content string leaked into finish_reason"
    assert finish_reason is None, f"finish_reason should be unset, got {finish_reason!r}"


# ---------------------------------------------------------------------------
# Callback handler: non-streaming + tool call nesting
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tool_call_nests_under_agent_span(
    in_memory_exporter: InMemorySpanExporter,
) -> None:
    """Tool spans opened inside an agent iteration become children of the agent span."""
    from openjiuwen.core.single_agent.rail.base import (
        AgentCallbackContext,
        TaskIterationInputs,
    )

    # v21: team_name and member_name are read from agent.team_name and agent.card.name
    # No ContextVar setup needed

    # Create team span (simulating Runner._maybe_attach_observability)
    _create_team_span("test_team")

    fw = Runner.callback_framework

    # Step 2: Agent invoke input
    session = MagicMock()
    session.get_session_id.return_value = "test_session"
    session.get_agent_id.return_value = "leader"
    session.get_agent_name.return_value = "leader"
    await fw.trigger(
        AgentEvents.AGENT_INVOKE_INPUT,
        {"agent_id": "leader", "user_input": "use the calc tool"},
        session=session,
    )

    # Step 3: Rail creates agent span (iteration 1)
    # v21: mock agent with team_name and card.name
    mock_agent = MagicMock()
    mock_agent.team_name = "test_team"
    mock_card = MagicMock()
    mock_card.name = "leader"
    mock_agent.card = mock_card

    rail = _TeamRails()
    inputs = TaskIterationInputs(iteration=1, query="use the calc tool", loop_event=None)
    ctx = AgentCallbackContext(agent=mock_agent, inputs=inputs)
    await rail.before_task_iteration(ctx)

    # Step 3: LLM call within the iteration
    messages = [{"role": "user", "content": "Use the calc tool."}]
    await fw.trigger(
        LLMCallEvents.LLM_INVOKE_INPUT,
        messages=messages,
        model="fake-llm-1",
    )

    # Step 4: Tool call within the iteration
    await fw.trigger(
        ToolCallEvents.TOOL_CALL_STARTED,
        tool_name="calc",
        tool_id="calc-1",
        inputs=((), {"expr": "6*7"}),
    )
    await fw.trigger(
        ToolCallEvents.TOOL_CALL_FINISHED,
        tool_name="calc",
        tool_id="calc-1",
        inputs=((), {"expr": "6*7"}),
        result=42,
    )

    await fw.trigger(
        LLMCallEvents.LLM_INVOKE_OUTPUT,
        messages=messages,
        result=_FakeAssistantMessage(content="42"),
    )

    # Step 5: Rail closes agent span
    await rail.after_task_iteration(ctx)

    # Verify: tool span is child of agent span
    agent_spans = [s for s in in_memory_exporter.get_finished_spans() if s.name.startswith("agent.leader.task_iteration")]
    tool_spans = _spans_by_name(in_memory_exporter, "tool.calc")
    assert agent_spans, "agent span missing"
    assert tool_spans, "tool span missing"
    agent_span = agent_spans[0]
    tool_span = tool_spans[0]
    assert _attr(tool_span, "gen_ai.tool.name") == "calc"
    assert tool_span.parent is not None
    assert tool_span.parent.span_id == agent_span.context.span_id

    # Cleanup
    from openjiuwen.agent_teams.observability.span_context import remove_team_span
    from opentelemetry.trace import Status, StatusCode
    ts = remove_team_span("test_team")
    if ts is not None and ts.is_recording():
        ts.set_status(Status(StatusCode.OK))
        ts.end()


@pytest.mark.asyncio
async def test_child_spans_inherit_member_name_from_agent_span(
    in_memory_exporter: InMemorySpanExporter,
) -> None:
    """llm.call and tool spans copy ``agentteam.member.name`` from the agent span.

    The agent iteration span is stamped ``AT_MEMBER_NAME`` by the Rail. Child
    spans opened by the callback handler must inherit it so that, when the
    agent span is closed abnormally, the orphaned llm.call/tool spans can
    still be traced back to the teammate that produced them.
    """
    from openjiuwen.core.single_agent.rail.base import (
        AgentCallbackContext,
        TaskIterationInputs,
    )
    from openjiuwen.agent_teams.observability.span_context import remove_team_span

    _create_team_span("test_team")

    fw = Runner.callback_framework
    session = MagicMock()
    session.get_session_id.return_value = "test_session"
    session.get_agent_id.return_value = "leader"
    session.get_agent_name.return_value = "leader"
    await fw.trigger(
        AgentEvents.AGENT_INVOKE_INPUT,
        {"agent_id": "leader", "user_input": "use the calc tool"},
        session=session,
    )

    mock_agent = _create_mock_agent(team_name="test_team", member_name="leader")
    rail = _TeamRails()
    inputs = TaskIterationInputs(iteration=1, query="use the calc tool", loop_event=None)
    ctx = AgentCallbackContext(agent=mock_agent, inputs=inputs)
    await rail.before_task_iteration(ctx)

    messages = [{"role": "user", "content": "Use the calc tool."}]
    await fw.trigger(
        LLMCallEvents.LLM_INVOKE_INPUT,
        messages=messages,
        model="fake-llm-1",
    )
    await fw.trigger(
        ToolCallEvents.TOOL_CALL_STARTED,
        tool_name="calc",
        tool_id="calc-1",
        inputs=((), {"expr": "6*7"}),
    )
    await fw.trigger(
        ToolCallEvents.TOOL_CALL_FINISHED,
        tool_name="calc",
        tool_id="calc-1",
        inputs=((), {"expr": "6*7"}),
        result=42,
    )
    await fw.trigger(
        LLMCallEvents.LLM_INVOKE_OUTPUT,
        messages=messages,
        result=_FakeAssistantMessage(content="42"),
    )

    await rail.after_task_iteration(ctx)

    llm_spans = _spans_by_name(in_memory_exporter, "llm.call")
    tool_spans = _spans_by_name(in_memory_exporter, "tool.calc")
    assert llm_spans, "llm.call span missing"
    assert tool_spans, "tool span missing"
    assert _attr(llm_spans[0], AT_MEMBER_NAME) == "leader"
    assert _attr(tool_spans[0], AT_MEMBER_NAME) == "leader"

    ts = remove_team_span("test_team")
    if ts is not None and ts.is_recording():
        from opentelemetry.trace import Status, StatusCode
        ts.set_status(Status(StatusCode.OK))
        ts.end()


@pytest.mark.asyncio
async def test_reasoning_span_inherits_member_name_from_agent_span(
    in_memory_exporter: InMemorySpanExporter,
) -> None:
    """The reasoning sub-span inherits ``agentteam.member.name``.

    Reasoning spans are created late, in ``_finalize_llm_span_output``,
    after the agent span may already have ended. The handler falls back to
    the parent llm.call span's attribute in that case; this test exercises
    the common path where the agent span is still alive (streaming within
    an iteration) and asserts the member name lands on the reasoning span.
    """
    from openjiuwen.core.single_agent.rail.base import (
        AgentCallbackContext,
        TaskIterationInputs,
    )
    from openjiuwen.agent_teams.observability.span_context import remove_team_span

    _create_team_span("test_team")

    fw = Runner.callback_framework
    session = MagicMock()
    session.get_session_id.return_value = "test_session"
    session.get_agent_id.return_value = "leader"
    session.get_agent_name.return_value = "leader"
    await fw.trigger(
        AgentEvents.AGENT_INVOKE_INPUT,
        {"agent_id": "leader", "user_input": "think step by step"},
        session=session,
    )

    mock_agent = _create_mock_agent(team_name="test_team", member_name="leader")
    rail = _TeamRails()
    inputs = TaskIterationInputs(iteration=1, query="think step by step", loop_event=None)
    ctx = AgentCallbackContext(agent=mock_agent, inputs=inputs)
    await rail.before_task_iteration(ctx)

    messages = [
        {"role": "system", "content": "You are a friendly helper."},
        {"role": "user", "content": "Compute 6 * 7."},
    ]
    await fw.trigger(
        LLMCallEvents.LLM_STREAM_INPUT,
        messages=messages,
        model="fake-llm-1",
    )
    for rc in ("Six times ", "seven equals forty-two."):
        await fw.trigger(
            LLMCallEvents.LLM_STREAM_OUTPUT,
            messages=messages,
            result=_FakeChunk(reasoning_content=rc),
        )
        await asyncio.sleep(0.01)
    for delta in ("4", "2"):
        await fw.trigger(
            LLMCallEvents.LLM_STREAM_OUTPUT,
            messages=messages,
            result=_FakeChunk(content=delta),
        )

    await fw.trigger(
        LLMCallEvents.LLM_OUTPUT,
        messages=messages,
        response="42",
        reasoning_content="Six times seven equals forty-two.",
        usage=_FakeUsage(reasoning_tokens=5),
    )

    await rail.after_task_iteration(ctx)

    reasoning_spans = _spans_by_name(in_memory_exporter, "llm.reasoning")
    llm_spans = _spans_by_name(in_memory_exporter, "llm.call")
    assert reasoning_spans, "llm.reasoning span missing"
    assert llm_spans, "llm.call span missing"
    assert _attr(reasoning_spans[0], AT_MEMBER_NAME) == "leader"
    # The parent llm.call span was stamped at open time and serves as the
    # fallback source for the reasoning sub-span.
    assert _attr(llm_spans[0], AT_MEMBER_NAME) == "leader"

    ts = remove_team_span("test_team")
    if ts is not None and ts.is_recording():
        from opentelemetry.trace import Status, StatusCode
        ts.set_status(Status(StatusCode.OK))
        ts.end()


# ---------------------------------------------------------------------------
# Callback handler: LLM response with both content and tool_calls
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_llm_response_with_content_and_tool_calls(
    in_memory_exporter: InMemorySpanExporter,
) -> None:
    """When LLM returns both content and tool_calls, both should be recorded."""
    fw = Runner.callback_framework

    # Team span is required as parent for LLM spans.
    _create_team_span("test_team")

    messages = [{"role": "user", "content": "What is the weather?"}]

    # Simulate LLM response with both content and tool_calls
    tool_call = {
        "id": "call_123",
        "type": "function",
        "function": {
            "name": "get_weather",
            "arguments": '{"location": "Beijing"}',
        },
    }

    await fw.trigger(
        LLMCallEvents.LLM_INVOKE_INPUT,
        messages=messages,
        model="fake-llm-1",
    )

    await fw.trigger(
        LLMCallEvents.LLM_INVOKE_OUTPUT,
        messages=messages,
        result=_FakeAssistantMessage(
            content="Let me check the weather for you.",
            tool_calls=[tool_call],
        ),
    )

    llm_spans = _spans_by_name(in_memory_exporter, "llm.call")
    assert llm_spans, "no llm.call span captured"
    span = llm_spans[0]

    # Both content and tool_calls should be recorded
    assert "Let me check the weather for you." in _completion_text(span)
    tool_calls_attr = _attr(span, "gen_ai.tool_calls", "")
    assert tool_calls_attr, "tool_calls should be recorded"
    assert "get_weather" in tool_calls_attr
    assert "Beijing" in tool_calls_attr


@pytest.mark.asyncio
async def test_prompt_includes_tool_calls_for_assistant_message(
    in_memory_exporter: InMemorySpanExporter,
) -> None:
    """Assistant messages with tool_calls get gen_ai.prompt.{i}.tool_calls attributes."""
    fw = Runner.callback_framework
    _create_team_span("test_team")

    # Simulate an LLM round where the context includes a prior assistant tool call.
    tool_call = {
        "id": "call_1",
        "type": "function",
        "function": {
            "name": "send_message",
            "arguments": '{"to":"user","content":"task done"}',
        },
    }
    messages = [
        {"role": "system", "content": "You are helpful."},
        {"role": "user", "content": "do the task"},
        {"role": "assistant", "content": "", "tool_calls": [tool_call]},
        {"role": "tool", "content": "Message sent", "tool_call_id": "call_1"},
        {"role": "user", "content": "continue"},
    ]

    await fw.trigger(
        LLMCallEvents.LLM_INVOKE_INPUT,
        messages=messages,
        model="fake-llm-1",
    )
    await fw.trigger(
        LLMCallEvents.LLM_INVOKE_OUTPUT,
        messages=messages,
        result=_FakeAssistantMessage(content="ok"),
    )

    span = _spans_by_name(in_memory_exporter, "llm.call")[0]

    prompts = _prompt_messages(span)

    # The assistant turn carries its tool calls; nothing else does.
    assistant = next(m for m in prompts if m["role"] == "assistant")
    assert "send_message" in json.dumps(assistant["tool_calls"], ensure_ascii=False)
    assert "task done" in json.dumps(assistant["tool_calls"], ensure_ascii=False)
    for message in prompts:
        if message["role"] != "assistant":
            assert "tool_calls" not in message, (
                f"{message['role']} message should not carry tool_calls"
            )


@pytest.mark.asyncio
async def test_llm_call_error_marks_span_error(
    in_memory_exporter: InMemorySpanExporter,
) -> None:
    """LLM_CALL_ERROR closes the open span with ERROR status and exception."""
    fw = Runner.callback_framework

    # Team span is required as parent for LLM spans.
    _create_team_span("test_team")

    await fw.trigger(
        LLMCallEvents.LLM_INVOKE_INPUT,
        messages=[{"role": "user", "content": "fail please"}],
        model="fake-llm-1",
    )
    await fw.trigger(
        LLMCallEvents.LLM_CALL_ERROR,
        error=RuntimeError("provider down"),
    )

    spans = _spans_by_name(in_memory_exporter, "llm.call")
    assert spans
    span = spans[0]
    from opentelemetry.trace import StatusCode

    assert span.status.status_code == StatusCode.ERROR
    assert "provider down" in (span.status.description or "")


# ---------------------------------------------------------------------------
# Monitor handler: team + member + message + task
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_team_monitor_handler_emits_team_and_task_spans(
    in_memory_exporter: InMemorySpanExporter,
) -> None:
    """End-to-end Monitor handler verifies team / task / message spans."""
    from openjiuwen.agent_teams.observability.span_context import set_team_span, remove_team_span

    config = ObservabilityConfig(enabled=True, sample_rate=1.0)
    handler = OtelTeamMonitorHandler(config)

    # v13: Team span is created by on_agent_invoke_input, not by monitor handler.
    # For this test, create it manually.
    from openjiuwen.agent_teams.observability.setup import get_tracer
    tracer = get_tracer("test")
    team_span = tracer.start_span(name="team.alpha", kind=SpanKind.SERVER)
    team_span.set_attribute("agentteam.team.name", "alpha")
    set_team_span(team_span, "alpha")

    try:
        await handler(
            EventMessage.from_event(
                TeamCreatedEvent(
                    team_name="alpha",
                    display_name="Alpha Team",
                    leader_member_name="leader",
                    created=1700000000,
                ),
            ),
        )
        await handler(
            EventMessage.from_event(MemberSpawnedEvent(team_name="alpha", member_name="alice")),
        )
        await handler(
            EventMessage.from_event(
                MemberStatusChangedEvent(
                    team_name="alpha",
                    member_name="alice",
                    old_status="UNSTARTED",
                    new_status="READY",
                ),
            ),
        )
        await handler(
            EventMessage.from_event(
                MessageEvent(
                    team_name="alpha",
                    message_id="m1",
                    from_member_name="leader",
                    to_member_name="alice",
                ),
            ),
        )
        await handler(
            EventMessage.from_event(
                BroadcastEvent(team_name="alpha", message_id="m2", from_member_name="leader"),
            ),
        )
        await handler(
            EventMessage.from_event(
                TaskCreatedEvent(team_name="alpha", task_id="t1", status="open"),
            ),
        )
        await handler(
            EventMessage.from_event(TaskCompletedEvent(team_name="alpha", task_id="t1")),
        )
        await handler(EventMessage.from_event(TeamCleanedEvent(team_name="alpha")))

        # Team span is owned by Runner's finally block, not by monitor_handler.
        # Close it manually here so it appears in the exporter.
        if team_span.is_recording():
            from opentelemetry.trace import Status, StatusCode
            team_span.set_status(Status(StatusCode.OK))
            team_span.end()

        team_spans = _spans_by_name(in_memory_exporter, "team.alpha")
        assert team_spans, "team root span missing"
        team_span_result = team_spans[0]
        assert _attr(team_span_result, "agentteam.team.name") == "alpha"
        assert _attr(team_span_result, "agentteam.team.display_name") == "Alpha Team"

        member_spans = _spans_by_name(in_memory_exporter, "member.alice.spawned")
        assert member_spans, "member.alice.spawned span missing"
        msg_spans = _spans_by_name(in_memory_exporter, "msg.leader->alice")
        assert msg_spans, "msg.leader->alice span missing"
        bc_spans = _spans_by_name(in_memory_exporter, "msg.broadcast.leader")
        assert bc_spans, "msg.broadcast.leader span missing"

        task_spans = _spans_by_name(in_memory_exporter, "task.t1")
        assert task_spans, "task span missing"
        task_span = task_spans[0]
        assert _attr(task_span, "agentteam.task.status") == "completed"
    finally:
        # Cleanup team span if still recording
        if team_span.is_recording():
            from opentelemetry.trace import Status, StatusCode
            team_span.set_status(Status(StatusCode.OK))
            team_span.end()
        remove_team_span("alpha")


def _new_plan_handler(team_name: str) -> tuple[OtelTeamMonitorHandler, Any]:
    """Create a monitor handler + an open team span for plan-mode tests.

    Mirrors the team-span setup in ``test_team_monitor_handler_emits_team_and_task_spans``:
    the handler uses the shared tracer registered by ``init_observability`` so
    child spans land in the per-test ``InMemorySpanExporter``.
    """
    from openjiuwen.agent_teams.observability.setup import get_tracer
    from openjiuwen.agent_teams.observability.span_context import set_team_span
    config = ObservabilityConfig(enabled=True, sample_rate=1.0)
    handler = OtelTeamMonitorHandler(config)
    team_span = get_tracer("test").start_span(name=f"team.{team_name}", kind=SpanKind.SERVER)
    team_span.set_attribute("agentteam.team.name", team_name)
    set_team_span(team_span, team_name)
    return handler, team_span


def _close_team_span(team_span: Any) -> None:
    if team_span.is_recording():
        from opentelemetry.trace import Status, StatusCode
        team_span.set_status(Status(StatusCode.OK))
        team_span.end()


@pytest.mark.asyncio
async def test_plan_request_advances_task_status_to_planning(
    in_memory_exporter: InMemorySpanExporter,
) -> None:
    """Plan-mode: TaskCreated -> TaskPlanRequest advances AT_TASK_STATUS to 'planning'.

    Plan mode never publishes TaskClaimedEvent; the request event itself carries
    status=planning and must be routed through _record_task_status_span.
    """
    from openjiuwen.agent_teams.observability.monitor_handler import _TASK_EVENT_TYPES
    from openjiuwen.agent_teams.observability.span_context import remove_team_span
    from openjiuwen.agent_teams.schema.events import TeamEvent

    assert TeamEvent.TASK_PLAN_REQUEST in _TASK_EVENT_TYPES
    assert TeamEvent.TASK_PLAN_RESPONSE in _TASK_EVENT_TYPES

    team = "plan_team"
    task_id = "plan-task-1"
    handler, team_span = _new_plan_handler(team)
    try:
        await handler(EventMessage.from_event(TaskCreatedEvent(
            team_name=team, task_id=task_id, status=TaskStatus.PENDING.value,
        )))
        await handler(EventMessage.from_event(TaskPlanRequestEvent(
            team_name=team, task_id=task_id, member_name="member-1",
            status=TaskStatus.PLANNING.value, plan_id="plan-1",
            member_plan_md="/tmp/plan.md", tool_call_id="tc-1",
        )))

        task_span = handler._task_spans.get(task_id)
        assert task_span is not None, "task span missing after create + plan_request"
        assert _attr(task_span, AT_TASK_STATUS) == "planning"
        assert _attr(task_span, "agentteam.task.plan_id") == "plan-1"
    finally:
        _close_team_span(team_span)
        remove_team_span(team)


@pytest.mark.asyncio
async def test_plan_response_approved_and_rejected_paths(
    in_memory_exporter: InMemorySpanExporter,
) -> None:
    """Plan response: approved -> in_progress + AT_PLAN_APPROVED=True;
    rejected -> status reverts to planning + AT_PLAN_APPROVED=False."""
    from openjiuwen.agent_teams.observability.span_context import remove_team_span

    team = "plan_team"
    task_id = "plan-task-2"
    feedback = "计划正确，请按计划执行"
    handler, team_span = _new_plan_handler(team)
    try:
        await handler(EventMessage.from_event(TaskCreatedEvent(
            team_name=team, task_id=task_id, status=TaskStatus.PENDING.value)))
        await handler(EventMessage.from_event(TaskPlanRequestEvent(
            team_name=team, task_id=task_id, member_name="member-1",
            status=TaskStatus.PLANNING.value, plan_id="plan-1",
            member_plan_md="/tmp/plan.md")))

        # approved
        await handler(EventMessage.from_event(TaskPlanResponseEvent(
            team_name=team, task_id=task_id, approved=True,
            status=TaskStatus.IN_PROGRESS.value, plan_id="plan-1",
            member_name="member-1", feedback=feedback, tool_call_id="tc-1")))
        task_span = handler._task_spans.get(task_id)
        assert _attr(task_span, AT_TASK_STATUS) == "in_progress"
        assert _attr(task_span, AT_PLAN_APPROVED) is True

        # rejected: status reverts to planning
        await handler(EventMessage.from_event(TaskPlanResponseEvent(
            team_name=team, task_id=task_id, approved=False,
            status=TaskStatus.PLANNING.value, plan_id="plan-1",
            member_name="member-1", feedback="需要修改")))
        assert _attr(task_span, AT_TASK_STATUS) == "planning"
        assert _attr(task_span, AT_PLAN_APPROVED) is False
    finally:
        _close_team_span(team_span)
        remove_team_span(team)


@pytest.mark.asyncio
async def test_plan_event_span_io_split_on_semantic_boundary(
    in_memory_exporter: InMemorySpanExporter,
) -> None:
    """Plan event child spans split input/output on semantic boundaries:
    plan_request: input=full payload, output={plan_id, status};
    plan_response: input={plan_id}, output={approved, feedback}."""
    from openjiuwen.agent_teams.observability.span_context import remove_team_span

    team = "plan_team"
    task_id = "plan-task-3"
    feedback = "计划正确，请按计划执行"
    handler, team_span = _new_plan_handler(team)
    try:
        await handler(EventMessage.from_event(TaskCreatedEvent(
            team_name=team, task_id=task_id, status=TaskStatus.PENDING.value)))
        await handler(EventMessage.from_event(TaskPlanRequestEvent(
            team_name=team, task_id=task_id, member_name="member-1",
            status=TaskStatus.PLANNING.value, plan_id="plan-1",
            member_plan_md="/tmp/plan.md")))
        await handler(EventMessage.from_event(TaskPlanResponseEvent(
            team_name=team, task_id=task_id, approved=True,
            status=TaskStatus.IN_PROGRESS.value, plan_id="plan-1",
            member_name="member-1", feedback=feedback)))

        finished = in_memory_exporter.get_finished_spans()
        plan_req_span = next(s for s in finished if s.name == f"task.{task_id}.plan_request")
        plan_resp_span = next(s for s in finished if s.name == f"task.{task_id}.plan_response")

        req_in = json.loads(_attr(plan_req_span, LANGFUSE_OBSERVATION_INPUT))
        req_out = json.loads(_attr(plan_req_span, LANGFUSE_OBSERVATION_OUTPUT))
        assert req_in["task_id"] == task_id
        assert req_in["member_plan_md"] == "/tmp/plan.md"
        assert req_out == {"plan_id": "plan-1", "status": "planning"}
        assert _attr(plan_req_span, AT_TASK_STATUS) == "planning"

        resp_in = json.loads(_attr(plan_resp_span, LANGFUSE_OBSERVATION_INPUT))
        resp_out = json.loads(_attr(plan_resp_span, LANGFUSE_OBSERVATION_OUTPUT))
        assert resp_in == {"plan_id": "plan-1"}
        assert resp_out == {"approved": True, "feedback": feedback}
        assert _attr(plan_resp_span, AT_TASK_STATUS) == "in_progress"
    finally:
        _close_team_span(team_span)
        remove_team_span(team)


# ---------------------------------------------------------------------------
# ObservabilityRail: task iteration spans
# ---------------------------------------------------------------------------


def _create_mock_agent(team_name: str = "test_team", member_name: str = "leader") -> MagicMock:
    """Create a mock agent with team_name and card.name attributes (v21 pattern)."""
    mock_agent = MagicMock()
    mock_agent.team_name = team_name
    mock_card = MagicMock()
    mock_card.name = member_name
    mock_agent.card = mock_card
    return mock_agent


@pytest.mark.asyncio
async def test_observability_rail_opens_and_closes_iteration_span(
    in_memory_exporter: InMemorySpanExporter,
) -> None:
    """Rail emits one agent.*.task_iteration span per before/after pair."""
    from openjiuwen.core.single_agent.rail.base import (
        AgentCallbackContext,
        TaskIterationInputs,
    )
    from openjiuwen.agent_teams.observability.span_context import remove_team_span

    # v21: team_name and member_name are read from agent.team_name and agent.card.name
    # Create team span (simulating Runner._maybe_attach_observability)
    _create_team_span("test_team")

    fw = Runner.callback_framework
    session = MagicMock()
    session.get_session_id.return_value = "test_session"
    session.get_agent_id.return_value = "leader"
    session.get_agent_name.return_value = "leader"
    await fw.trigger(
        AgentEvents.AGENT_INVOKE_INPUT,
        {"agent_id": "leader", "user_input": "hello"},
        session=session,
    )

    # v21: mock agent with team_name and card.name
    mock_agent = _create_mock_agent()
    rail = _TeamRails()
    inputs = TaskIterationInputs(iteration=3, loop_event=None, is_follow_up=True)
    ctx = AgentCallbackContext(agent=mock_agent, inputs=inputs)

    await rail.before_task_iteration(ctx)
    await rail.after_task_iteration(ctx)

    # v13: span name is agent.{member}.task_iteration.{n}
    iter_spans = [s for s in in_memory_exporter.get_finished_spans()
                  if s.name.startswith("agent.") and "task_iteration.3" in s.name]
    assert iter_spans, "agent.*.task_iteration.3 span missing"
    span = iter_spans[0]
    assert _attr(span, "deepagent.task.iteration") == 3
    assert _attr(span, "deepagent.task.is_follow_up") is True
    # v13: observation type is AGENT
    assert _attr(span, "langfuse.observation.type") == "agent"

    # Cleanup
    remove_team_span("test_team")


@pytest.mark.asyncio
async def test_observability_rail_marks_error_on_exception(
    in_memory_exporter: InMemorySpanExporter,
) -> None:
    """When ctx.exception is set, the iteration span closes as ERROR."""
    from openjiuwen.core.single_agent.rail.base import (
        AgentCallbackContext,
        TaskIterationInputs,
    )
    from openjiuwen.agent_teams.observability.span_context import remove_team_span

    # v21: team_name and member_name are read from agent.team_name and agent.card.name
    # Create team span (simulating Runner._maybe_attach_observability)
    _create_team_span("test_team")

    fw = Runner.callback_framework
    session = MagicMock()
    session.get_session_id.return_value = "test_session"
    session.get_agent_id.return_value = "leader"
    session.get_agent_name.return_value = "leader"
    await fw.trigger(
        AgentEvents.AGENT_INVOKE_INPUT,
        {"agent_id": "leader", "user_input": "hello"},
        session=session,
    )

    # v21: mock agent with team_name and card.name
    mock_agent = _create_mock_agent()
    rail = _TeamRails()
    inputs = TaskIterationInputs(iteration=1, loop_event=None)
    ctx = AgentCallbackContext(agent=mock_agent, inputs=inputs)
    ctx.exception = ValueError("kaboom")

    await rail.before_task_iteration(ctx)
    await rail.after_task_iteration(ctx)

    # v13: span name is agent.{member}.task_iteration.{n}
    iter_spans = [s for s in in_memory_exporter.get_finished_spans()
                  if s.name.startswith("agent.") and "task_iteration.1" in s.name]
    assert iter_spans
    from opentelemetry.trace import StatusCode

    assert iter_spans[0].status.status_code == StatusCode.ERROR

    # Cleanup
    remove_team_span("test_team")


# ---------------------------------------------------------------------------
# Configuration: enabled toggle and redaction
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_disabled_config_is_a_noop() -> None:
    """init_observability(enabled=False) registers no callbacks and exports nothing."""
    exporter = InMemorySpanExporter()
    init_observability(
        ObservabilityConfig(enabled=False),
        span_exporter_override=exporter,
    )
    fw = Runner.callback_framework
    await fw.trigger(
        LLMCallEvents.LLM_INVOKE_INPUT,
        messages=[{"role": "user", "content": "hi"}],
        model="fake-llm-1",
    )
    await fw.trigger(
        LLMCallEvents.LLM_INVOKE_OUTPUT,
        messages=[],
        result=_FakeAssistantMessage(content="hello"),
    )
    shutdown_observability()
    assert exporter.get_finished_spans() == ()


@pytest.mark.asyncio
async def test_redaction_replaces_prompt_and_completion_text() -> None:
    """When redaction is on, prompt/completion attributes carry sha256 prefixes."""
    exporter = InMemorySpanExporter()
    init_observability(
        ObservabilityConfig(
            enabled=True,
            redact_prompts=True,
            redact_completions=True,
        ),
        span_exporter_override=exporter,
    )
    try:
        # Team span is required as parent for LLM spans.
        _create_team_span("test_team")

        fw = Runner.callback_framework
        await fw.trigger(
            LLMCallEvents.LLM_INVOKE_INPUT,
            messages=[{"role": "user", "content": "secret prompt"}],
            model="fake-llm-1",
        )
        await fw.trigger(
            LLMCallEvents.LLM_INVOKE_OUTPUT,
            messages=[],
            result=_FakeAssistantMessage(content="secret answer"),
        )
        spans = [s for s in exporter.get_finished_spans() if s.name == "llm.call"]
        assert spans
        prompt = _prompt_messages(spans[0])[0]["content"]
        completion = _completion_text(spans[0])
        assert prompt.startswith("sha256:") and "secret" not in prompt
        assert completion.startswith("sha256:") and "secret" not in completion
    finally:
        shutdown_observability()


# ---------------------------------------------------------------------------
# Agent invoke spans
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_agent_invoke_creates_team_span(
    in_memory_exporter: InMemorySpanExporter,
) -> None:
    """v18: Team span is created by Runner._maybe_attach_observability (not by callback_handler).
    After _create_team_span + AGENT_INVOKE_INPUT, the team span exists with correct attributes.
    AGENT_INVOKE_OUTPUT does NOT close team span.
    Team span is closed in finalize_team_trace (called from team_runner finally)."""
    from openjiuwen.agent_teams.observability.span_context import get_team_span, remove_team_span

    # v21: team_name is read from agent.team_name, no ContextVar needed
    # v18: Runner creates team span before agent invoke
    _create_team_span("test_team")

    fw = Runner.callback_framework
    # Use a simple session without get_agent_name (AgentTeamSession doesn't have it)
    session = MagicMock()
    session.get_session_id.return_value = "test_session"
    # Ensure get_agent_name is not present (or returns None)
    del session.get_agent_name

    await fw.trigger(
        AgentEvents.AGENT_INVOKE_INPUT,
        {"agent_id": "leader", "user_input": "hello"},
        session=session,
    )

    # v18: Team span was created by _create_team_span (simulating runner),
    # and should still exist and be recording after AGENT_INVOKE_INPUT
    team_span = get_team_span("test_team")
    assert team_span is not None, "team span should exist after _create_team_span + AGENT_INVOKE_INPUT"
    assert team_span.is_recording(), "team span should be recording"
    assert _attr(team_span, "agentteam.team.name") == "test_team"

    # v15: After invoke_output, team span should STILL be recording
    # (not closed in on_agent_invoke_output anymore)
    await fw.trigger(
        AgentEvents.AGENT_INVOKE_OUTPUT,
        {"agent_id": "leader", "user_input": "hello"},
        session=session,
        result="acknowledged",
    )

    team_span_after = get_team_span("test_team")
    assert team_span_after is not None, "v15: team span should NOT be closed in invoke_output"
    assert team_span_after.is_recording(), "v15: team span should still be recording"

    # Team span is closed in finalize_team_trace (called from team_runner finally)
    # For this test, we manually close it
    from opentelemetry.trace import Status, StatusCode
    team_span.set_status(Status(StatusCode.OK))
    team_span.end()
    remove_team_span("test_team")

    # Now the span should be in the exporter (finished)
    team_spans = _spans_by_name(in_memory_exporter, "team.test_team")
    assert team_spans, "team span should be in exporter after being closed"


# ---------------------------------------------------------------------------
# Hypothesis verification: agent span end does not affect team span visibility
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_team_span_survives_after_rail_iteration(
    in_memory_exporter: InMemorySpanExporter,
) -> None:
    """Verify: when rail closes an agent span (iteration end),
    the team span is still visible and accessible via get_team_span().

    v13: Agent spans are created/closed by ObservabilityRail per iteration.
    Team span remains accessible across iterations.
    """
    from openjiuwen.agent_teams.observability.span_context import (
        get_team_span,
        reset_all,
        remove_team_span,
    )
    from openjiuwen.core.single_agent.rail.base import (
        AgentCallbackContext,
        TaskIterationInputs,
    )

    # Reset state to ensure clean test
    reset_all()

    # v21: team_name and member_name are read from agent.team_name and agent.card.name
    # Create team span (simulating Runner._maybe_attach_observability)
    _create_team_span("test_team")

    fw = Runner.callback_framework

    # Step 1: Agent invoke input
    session = MagicMock()
    session.get_session_id.return_value = "test_session"
    session.get_agent_id.return_value = "leader"
    session.get_agent_name.return_value = "leader"

    await fw.trigger(
        AgentEvents.AGENT_INVOKE_INPUT,
        {"agent_id": "leader", "user_input": "hello"},
        session=session,
    )

    # Verify team span was created
    team_span_before = get_team_span("test_team")
    assert team_span_before is not None, "team span should be created"
    assert team_span_before.is_recording() is True, "team span should be recording"

    # Step 2: Rail creates and closes agent span (iteration 1)
    # v21: mock agent with team_name and card.name
    mock_agent = _create_mock_agent()
    rail = _TeamRails()
    inputs = TaskIterationInputs(iteration=1, query="hello", loop_event=None)
    ctx = AgentCallbackContext(agent=mock_agent, inputs=inputs)
    await rail.before_task_iteration(ctx)
    await rail.after_task_iteration(ctx)

    # Step 3: KEY VERIFICATION - team span is STILL visible and recording
    team_span_after = get_team_span("test_team")
    assert team_span_after is not None, "team span should STILL be accessible after iteration ends"
    assert team_span_after.is_recording() is True, "team span should STILL be recording"

    # The agent span should be in finished spans
    agent_spans_in_exporter = [s for s in in_memory_exporter.get_finished_spans()
                               if s.name.startswith("agent.leader.task_iteration")]
    assert agent_spans_in_exporter, "agent iteration span should be in exporter (was ended)"

    # Verify parent-child relationship: agent span was child of team span
    agent_span = agent_spans_in_exporter[0]
    assert agent_span.parent is not None, "agent span should have a parent"
    assert agent_span.parent.span_id == team_span_after.context.span_id, \
        "agent span's parent should be team span"

    # Cleanup: end team span manually
    from opentelemetry.trace import Status, StatusCode
    ts = remove_team_span("test_team")
    if ts is not None and ts.is_recording():
        ts.set_attribute("langfuse.observation.output", "test_cleanup")
        ts.set_status(Status(StatusCode.OK))
        ts.end()


# ---------------------------------------------------------------------------
# v14: Trace isolation and span tree shape verification
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_two_runs_produce_two_separate_traces(
    in_memory_exporter: InMemorySpanExporter,
) -> None:
    """v15: Two Runner.run calls produce two independent traces.
    Each trace has its own team span as root.
    Team span is closed in finalize_team_trace (called from team_runner finally)."""
    from openjiuwen.agent_teams.observability.span_context import remove_team_span, get_team_span
    from openjiuwen.agent_teams.observability.setup import finalize_team_trace
    from openjiuwen.core.single_agent.rail.base import (
        AgentCallbackContext,
        TaskIterationInputs,
    )

    # v21: team_name and member_name are read from agent.team_name and agent.card.name
    fw = Runner.callback_framework
    session = MagicMock()
    session.get_session_id.return_value = "test_session"

    # --- Run 1 ---
    # v18: Runner creates team span before agent invoke
    _create_team_span("test_team")
    await fw.trigger(
        AgentEvents.AGENT_INVOKE_INPUT,
        {"agent_id": "leader", "user_input": "run 1 query"},
        session=session,
    )
    # Rail iteration
    # v21: mock agent with team_name and card.name
    mock_agent = _create_mock_agent()
    rail = _TeamRails()
    inputs = TaskIterationInputs(iteration=1, query="run 1 query", loop_event=None)
    ctx = AgentCallbackContext(agent=mock_agent, inputs=inputs)
    await rail.before_task_iteration(ctx)
    await rail.after_task_iteration(ctx)
    # End run 1 (invoke_output does NOT close team span)
    await fw.trigger(
        AgentEvents.AGENT_INVOKE_OUTPUT,
        {"agent_id": "leader", "user_input": "run 1 query"},
        session=session,
        result="run 1 result",
    )

    # Verify team span is still recording after invoke_output
    assert get_team_span() is not None, "team span should still exist after invoke_output"

    # Close team span via finalize_team_trace (simulates team_runner finally)
    finalize_team_trace("test_team")

    # Verify team span is cleared after finalize
    assert get_team_span() is None, "team span ContextVar should be cleared after finalize"

    # --- Run 2 ---
    # v18: Runner creates team span before agent invoke (new span for run 2)
    _create_team_span("test_team")
    await fw.trigger(
        AgentEvents.AGENT_INVOKE_INPUT,
        {"agent_id": "leader", "user_input": "run 2 query"},
        session=session,
    )
    # Rail iteration
    inputs2 = TaskIterationInputs(iteration=1, query="run 2 query", loop_event=None)
    ctx2 = AgentCallbackContext(agent=mock_agent, inputs=inputs2)
    await rail.before_task_iteration(ctx2)
    await rail.after_task_iteration(ctx2)
    # End run 2
    await fw.trigger(
        AgentEvents.AGENT_INVOKE_OUTPUT,
        {"agent_id": "leader", "user_input": "run 2 query"},
        session=session,
        result="run 2 result",
    )

    # Close team span via finalize_team_trace
    finalize_team_trace("test_team")

    # Verify: 2 team spans (2 traces)
    team_spans = _spans_by_name(in_memory_exporter, "team.test_team")
    assert len(team_spans) == 2, f"expected 2 team spans (2 traces), got {len(team_spans)}"

    # Verify: 2 agent spans (1 per run)
    agent_spans = [s for s in in_memory_exporter.get_finished_spans()
                   if s.name.startswith("agent.leader.task_iteration")]
    assert len(agent_spans) == 2, f"expected 2 agent spans, got {len(agent_spans)}"

    # Verify: each agent span's parent is a team span
    team_span_ids = {s.context.span_id for s in team_spans}
    for agent_span in agent_spans:
        assert agent_span.parent is not None, "agent span should have parent"
        assert agent_span.parent.span_id in team_span_ids, \
            "agent span parent should be a team span"

    remove_team_span("test_team")


@pytest.mark.asyncio
async def test_member_invoke_does_not_close_team_span(
    in_memory_exporter: InMemorySpanExporter,
) -> None:
    """v15: Member's AGENT_INVOKE_OUTPUT does NOT close the team span.
    Team span is closed in finalize_team_trace (called from team_runner finally)."""
    from openjiuwen.agent_teams.observability.span_context import remove_team_span, get_team_span
    from openjiuwen.agent_teams.observability.setup import finalize_team_trace

    # v21: team_name and member_name are read from agent.team_name and agent.card.name
    fw = Runner.callback_framework
    session = MagicMock()
    session.get_session_id.return_value = "test_session"

    # v18: Runner creates team span before agent invoke
    _create_team_span("test_team")

    # Leader invoke
    await fw.trigger(
        AgentEvents.AGENT_INVOKE_INPUT,
        {"agent_id": "leader", "user_input": "hello"},
        session=session,
    )
    assert get_team_span() is not None

    # Member invoke_output should NOT close team span
    member_session = MagicMock()
    member_session.get_session_id.return_value = "test_session"

    await fw.trigger(
        AgentEvents.AGENT_INVOKE_OUTPUT,
        {"agent_id": "test_team_worker", "user_input": "done"},
        session=member_session,
        result="worker result",
    )

    # Team span should still be alive (member didn't close it)
    team_span = get_team_span()
    assert team_span is not None, "team span should NOT be closed by member invoke_output"
    assert team_span.is_recording(), "team span should still be recording"

    # Now close via finalize_team_trace
    finalize_team_trace("test_team")

    # Now team span should be closed
    assert get_team_span() is None, "team span should be closed after finalize_team_trace"

    remove_team_span("test_team")


@pytest.mark.asyncio
async def test_span_tree_shape(
    in_memory_exporter: InMemorySpanExporter,
) -> None:
    """v15: Verify the correct span tree shape:
    team.{name} (root)
      ├── agent.leader.task_iteration.1
      │       ├── llm.call
      │       └── tool.xxx
    No duplicate team spans, no orphan spans.
    Team span is closed in finalize_team_trace."""
    from openjiuwen.agent_teams.observability.span_context import remove_team_span
    from openjiuwen.agent_teams.observability.setup import finalize_team_trace
    from openjiuwen.core.single_agent.rail.base import (
        AgentCallbackContext,
        TaskIterationInputs,
    )

    # v21: team_name and member_name are read from agent.team_name and agent.card.name
    fw = Runner.callback_framework
    session = MagicMock()
    session.get_session_id.return_value = "test_session"

    # v18: Runner creates team span before agent invoke
    _create_team_span("test_team")

    # Step 1: Agent invoke input
    await fw.trigger(
        AgentEvents.AGENT_INVOKE_INPUT,
        {"agent_id": "leader", "user_input": "use the calc tool"},
        session=session,
    )

    # Step 2: Rail creates agent span (iteration 1)
    # v21: mock agent with team_name and card.name
    mock_agent = _create_mock_agent()
    rail = _TeamRails()
    inputs = TaskIterationInputs(iteration=1, query="use the calc tool", loop_event=None)
    ctx = AgentCallbackContext(agent=mock_agent, inputs=inputs)
    await rail.before_task_iteration(ctx)

    # Step 3: LLM call within the iteration
    messages = [{"role": "user", "content": "Use the calc tool."}]
    await fw.trigger(
        LLMCallEvents.LLM_INVOKE_INPUT,
        messages=messages,
        model="fake-llm-1",
    )

    # Step 4: Tool call within the iteration
    await fw.trigger(
        ToolCallEvents.TOOL_CALL_STARTED,
        tool_name="calc",
        tool_id="calc-1",
        inputs=((), {"expr": "6*7"}),
    )
    await fw.trigger(
        ToolCallEvents.TOOL_CALL_FINISHED,
        tool_name="calc",
        tool_id="calc-1",
        inputs=((), {"expr": "6*7"}),
        result=42,
    )

    await fw.trigger(
        LLMCallEvents.LLM_INVOKE_OUTPUT,
        messages=messages,
        result=_FakeAssistantMessage(content="42"),
    )

    # Step 5: Rail closes agent span
    await rail.after_task_iteration(ctx)

    # Step 6: invoke_output does NOT close team span
    await fw.trigger(
        AgentEvents.AGENT_INVOKE_OUTPUT,
        {"agent_id": "leader", "user_input": "use the calc tool"},
        session=session,
        result="42",
    )

    # Step 7: finalize_team_trace closes team span
    finalize_team_trace("test_team")

    # Verify tree shape
    all_spans = in_memory_exporter.get_finished_spans()

    # Exactly 1 team span as root
    team_spans = [s for s in all_spans if s.name == "team.test_team"]
    assert len(team_spans) == 1, f"expected exactly 1 team span, got {len(team_spans)}"
    team_span = team_spans[0]
    assert team_span.parent is None, "team span should be ROOT (no parent)"

    # Exactly 1 agent span, parent = team span
    agent_spans = [s for s in all_spans if s.name.startswith("agent.leader.task_iteration")]
    assert len(agent_spans) == 1, f"expected 1 agent span, got {len(agent_spans)}"
    agent_span = agent_spans[0]
    assert agent_span.parent is not None
    assert agent_span.parent.span_id == team_span.context.span_id, \
        "agent span parent should be team span"

    # LLM span parent = agent span
    llm_spans = [s for s in all_spans if s.name == "llm.call"]
    assert llm_spans, "llm.call span should exist"
    llm_span = llm_spans[0]
    assert llm_span.parent is not None
    assert llm_span.parent.span_id == agent_span.context.span_id, \
        "llm span parent should be agent span"

    # Tool span parent = agent span
    tool_spans = [s for s in all_spans if s.name == "tool.calc"]
    assert tool_spans, "tool.calc span should exist"
    tool_span = tool_spans[0]
    assert tool_span.parent is not None
    assert tool_span.parent.span_id == agent_span.context.span_id, \
        "tool span parent should be agent span"

    # No orphan spans (every non-root span's parent exists)
    span_ids = {s.context.span_id for s in all_spans}
    for s in all_spans:
        if s.parent is not None:
            assert s.parent.span_id in span_ids, \
                f"orphan span: {s.name} parent {s.parent.span_id} not found"

    remove_team_span("test_team")


@pytest.mark.asyncio
async def test_team_span_uses_agent_team_name(
    in_memory_exporter: InMemorySpanExporter,
) -> None:
    """v21: Team span name comes from agent.team_name attribute.

    The team span is created by Runner._maybe_attach_observability with the
    correct team_name, and Rail reads team_name from agent.team_name.
    """
    from openjiuwen.agent_teams.observability.span_context import get_team_span, remove_team_span

    # v21: team_name is read from agent.team_name, no ContextVar needed
    real_team_name = "my_custom_team"

    # v18: Runner creates team span before agent invoke
    _create_team_span(real_team_name)

    fw = Runner.callback_framework
    session = MagicMock()
    session.get_session_id.return_value = "test_session"
    session.get_team_id.return_value = "agent_team"  # default value (ignored)
    del session.get_agent_name

    await fw.trigger(
        AgentEvents.AGENT_INVOKE_INPUT,
        {"agent_id": "leader", "user_input": "hello"},
        session=session,
    )

    # Team span should use the team_name passed to _create_team_span
    team_span = get_team_span(real_team_name)
    assert team_span is not None, "team span should be created"
    assert team_span.is_recording(), "team span should be recording"
    assert _attr(team_span, "agentteam.team.name") == real_team_name, \
        f"team span name should be '{real_team_name}', not 'agent_team'"

    # Verify trace name comes from span name (Langfuse auto-maps root span name)
    assert team_span.name == f"team.{real_team_name}", \
        f"span name should be 'team.{real_team_name}'"
    tags = _attr(team_span, "langfuse.trace.tags")
    assert tags is not None
    assert real_team_name in tags, f"tags should contain '{real_team_name}'"

    # Cleanup
    from opentelemetry.trace import Status, StatusCode
    team_span.set_status(Status(StatusCode.OK))
    team_span.end()
    remove_team_span(real_team_name)

    # Verify exported span has correct team name
    team_spans = _spans_by_name(in_memory_exporter, f"team.{real_team_name}")
    assert team_spans, f"team span 'team.{real_team_name}' should be in exporter"
    assert _attr(team_spans[0], "agentteam.team.name") == real_team_name


@pytest.mark.asyncio
async def test_cross_iteration_prompt_delta_uses_team_span_count(
    in_memory_exporter: InMemorySpanExporter,
) -> None:
    """Iteration 2's LLM call emits the full prompt (not delta).

    The per-member prev message_count is stored on the team span (keyed by
    agent_id) so it survives across iterations.  ``langfuse.observation.input``
    still uses delta (only new messages), but per-message ``gen_ai.prompt.{i}.*``
    attributes use the full prompt so Langfuse always shows the complete context.
    """
    from openjiuwen.agent_teams.observability.span_context import (
        get_team_span,
        remove_team_span,
    )
    from openjiuwen.agent_teams.observability.setup import finalize_team_trace
    from openjiuwen.core.single_agent.rail.base import (
        AgentCallbackContext,
        TaskIterationInputs,
    )

    _create_team_span("test_team")
    fw = Runner.callback_framework
    session = MagicMock()
    session.get_session_id.return_value = "test_session"
    mock_agent = _create_mock_agent()
    rail = _TeamRails()

    # --- Iteration 1: system + 3 user messages ---
    inputs1 = TaskIterationInputs(iteration=1, query="iter1", loop_event=None)
    ctx1 = AgentCallbackContext(agent=mock_agent, inputs=inputs1)
    await rail.before_task_iteration(ctx1)
    msgs1 = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "m1"},
        {"role": "user", "content": "m2"},
        {"role": "user", "content": "m3"},
    ]
    await fw.trigger(
        LLMCallEvents.LLM_INVOKE_INPUT,
        messages=msgs1,
        model="fake-llm-1",
    )
    await fw.trigger(
        LLMCallEvents.LLM_INVOKE_OUTPUT,
        messages=msgs1,
        result=_FakeAssistantMessage(content="ok"),
    )
    await rail.after_task_iteration(ctx1)

    # Team span must now carry the per-member prev count for this agent.
    team_span = get_team_span()
    agent_id = _attr(_get_iter_span(in_memory_exporter, 1), AT_AGENT_ID)
    assert agent_id, "iteration 1 span should carry agentteam.agent.id"
    prev_count_key = f"{GEN_AI_REQUEST_MESSAGE_COUNT_PREFIX}{agent_id}"
    assert _attr(team_span, prev_count_key) == len(msgs1), (
        "team span should record iteration 1's message count per-member"
    )

    # --- Iteration 2: same agent, 2 new messages appended ---
    inputs2 = TaskIterationInputs(iteration=2, query="iter2", loop_event=None)
    ctx2 = AgentCallbackContext(agent=mock_agent, inputs=inputs2)
    await rail.before_task_iteration(ctx2)
    msgs2 = msgs1 + [
        {"role": "user", "content": "m4"},
        {"role": "user", "content": "m5"},
    ]
    await fw.trigger(
        LLMCallEvents.LLM_INVOKE_INPUT,
        messages=msgs2,
        model="fake-llm-1",
    )
    await fw.trigger(
        LLMCallEvents.LLM_INVOKE_OUTPUT,
        messages=msgs2,
        result=_FakeAssistantMessage(content="ok2"),
    )
    await rail.after_task_iteration(ctx2)

    finalize_team_trace("test_team")

    # Iteration 2's llm.call span carries the FULL prompt (system + all user
    # messages m1-m5) as attributes — not delta.
    llm_spans = _spans_by_name(in_memory_exporter, "llm.call")
    assert len(llm_spans) >= 2
    iter2_llm = llm_spans[-1]
    prompts = _prompt_messages(iter2_llm)
    assert prompts[0]["role"] == "system"
    # m1/m2/m3 ARE re-emitted in iteration 2 (full prompt, not delta).
    assert [message["content"] for message in prompts[1:]] == [
        "m1", "m2", "m3", "m4", "m5",
    ], "iteration 2 should carry the full prompt, not a delta"
    # observation.input still uses delta — iteration 2 only has new messages.
    input_json = _attr(iter2_llm, "langfuse.observation.input", "")
    assert "m4" in input_json and "m5" in input_json, (
        "observation.input should contain new messages (delta)"
    )
    assert "m1" not in input_json and "m2" not in input_json, (
        "observation.input should NOT re-emit iteration 1 messages"
    )

    remove_team_span("test_team")


def _get_iter_span(exporter: InMemorySpanExporter, iteration: int) -> Any:
    """Return the agent task_iteration span for the given iteration number."""
    needle = f"task_iteration.{iteration}"
    for s in exporter.get_finished_spans():
        if s.name.startswith("agent.") and needle in s.name:
            return s
    raise AssertionError(f"no agent iteration {iteration} span found")


@pytest.mark.asyncio
async def test_a_long_conversation_costs_a_fixed_number_of_attributes(
    in_memory_exporter: InMemorySpanExporter,
) -> None:
    """A huge prompt must not evict the top-level gen_ai.* request attrs.

    OTel BoundedAttributes evicts FIFO (oldest first). The top-level
    gen_ai.system / operation.name / provider.name / request.model are written
    before the prompt loop, so without the tail-cap they'd be evicted once the
    prompt attributes fill the 200-attribute budget.
    """
    from openjiuwen.agent_teams.observability.span_context import remove_team_span
    from openjiuwen.core.single_agent.rail.base import (
        AgentCallbackContext,
        TaskIterationInputs,
    )

    _create_team_span("test_team")
    fw = Runner.callback_framework
    session = MagicMock()
    session.get_session_id.return_value = "test_session"
    mock_agent = _create_mock_agent()
    rail = _TeamRails()
    inputs = TaskIterationInputs(iteration=1, query="big", loop_event=None)
    ctx = AgentCallbackContext(agent=mock_agent, inputs=inputs)
    await rail.before_task_iteration(ctx)

    # 1 system + 300 user messages → far exceeds the 200-attr cap.
    big_messages = [{"role": "system", "content": "sys"}]
    big_messages += [{"role": "user", "content": f"msg-{i}"} for i in range(300)]
    await fw.trigger(
        LLMCallEvents.LLM_INVOKE_INPUT,
        messages=big_messages,
        model="fake-llm-1",
    )
    await fw.trigger(
        LLMCallEvents.LLM_INVOKE_OUTPUT,
        messages=big_messages,
        result=_FakeAssistantMessage(content="ok"),
    )
    await rail.after_task_iteration(ctx)
    from openjiuwen.agent_teams.observability.setup import finalize_team_trace

    finalize_team_trace("test_team")

    llm_span = _spans_by_name(in_memory_exporter, "llm.call")[-1]
    # Top-level request attrs must survive (not FIFO-evicted by the prompt flood).
    assert _attr(llm_span, "gen_ai.system") == "openjiuwen-test", (
        "gen_ai.system must survive the prompt attribute flood"
    )
    assert _attr(llm_span, "gen_ai.operation.name") == "chat"
    assert _attr(llm_span, "gen_ai.provider.name") is not None
    assert _attr(llm_span, "gen_ai.request.model") == "fake-llm-1"
    # The per-span message_count is still recorded.
    assert _attr(llm_span, GEN_AI_REQUEST_MESSAGE_COUNT) == len(big_messages)

    # A long conversation costs a fixed number of attributes: the messages
    # ride in one structured value, so nothing competes with the request's own
    # identity attributes for the span's budget.
    attrs = dict(llm_span.attributes or {})
    user_messages = [m for m in _prompt_messages(llm_span) if m["role"] == "user"]
    assert len(user_messages) == 300, (
        f"every message must be recorded, got {len(user_messages)}"
    )
    assert user_messages[0]["content"] == "msg-0"
    assert user_messages[-1]["content"] == "msg-299"
    for key in (
        "gen_ai.request.model",
        "gen_ai.system",
        "gen_ai.request.message_count",
        "openjiuwen.request.number",
    ):
        assert key in attrs, f"{key} must survive a long conversation"
    # The exported span also carries Langfuse's derived per-message view, which
    # is allowed to scale -- it is built at export, where no limit applies. What
    # must stay fixed-size is the recorded span underneath it.
    recorded = [
        key for key in attrs
        if not key.startswith(("gen_ai.prompt.", "gen_ai.completion."))
    ]
    assert len(recorded) < 200, (
        f"the recorded span must stay far below the cap, got {len(recorded)}"
    )

    remove_team_span("test_team")


# ---------------------------------------------------------------------------
# Concurrent worker span disambiguation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_find_llm_span_disambiguates_concurrent_workers(
    in_memory_exporter: InMemorySpanExporter,
) -> None:
    """Peek must return the right llm.call span, or none at all.

    Covers the fallback ``_find_llm_span`` uses for callbacks that carry no
    LLM call id (a model wrapper that bypasses ``Model``, or a test triggering
    the events directly):

    1. **Cross-worker**: two workers each with one LLM span — parent
       matching picks the span whose parent is the current agent.
    2. **Same-parent ambiguity**: one worker with two concurrent LLM spans —
       parent matching cannot tell them apart, so it answers None. Writing a
       completion onto the wrong span is worse than losing it; the id-based
       path covered by ``test_concurrent_llm_requests_never_cross_write``
       is what resolves this case in production.
    """
    from openjiuwen.agent_teams.observability.span_context import (
        LlmSpanState,
        get_active_span_tracker,
        remove_team_span,
        set_current_agent_span,
    )
    from openjiuwen.agent_teams.observability.setup import get_tracer
    from opentelemetry.trace import SpanKind, set_span_in_context
    from opentelemetry import context as otel_context

    team_span = _create_team_span("test_team")
    tracer = get_tracer("test")
    tracker = get_active_span_tracker()

    agent_a = tracer.start_span(
        "agent.worker_a.task_iteration.1",
        context=set_span_in_context(team_span),
        kind=SpanKind.INTERNAL,
    )
    agent_b = tracer.start_span(
        "agent.worker_b.task_iteration.1",
        context=set_span_in_context(team_span),
        kind=SpanKind.INTERNAL,
    )

    set_current_agent_span(agent_a)
    llm_a = tracer.start_span(
        "llm.call", context=set_span_in_context(agent_a, otel_context.get_current()),
        kind=SpanKind.CLIENT,
    )
    # Attach state under the production attribute name (``otel_llm_state``);
    # ``_find_llm_span`` reads ``start_ns`` from it via getattr, so a name
    # mismatch would silently fall back to 0 and make max() non-deterministic.
    llm_a.otel_llm_state = LlmSpanState(span=llm_a, start_ns=1_000)

    set_current_agent_span(agent_b)
    llm_b = tracer.start_span(
        "llm.call", context=set_span_in_context(agent_b, otel_context.get_current()),
        kind=SpanKind.CLIENT,
    )
    llm_b.otel_llm_state = LlmSpanState(span=llm_b, start_ns=1_000)

    # Cross-worker: ContextVar is agent_b → peek returns llm_b (parent match).
    peek_b = tracker.peek_current_llm_span()
    assert peek_b is not None and peek_b.context.span_id == llm_b.context.span_id

    # Switch to agent_a → should return llm_a.
    set_current_agent_span(agent_a)
    peek_a = tracker.peek_current_llm_span()
    assert peek_a is not None and peek_a.context.span_id == llm_a.context.span_id

    # ── Same-parent ambiguity: two LLM spans under one worker ────────
    # Both share agent_a as parent and neither callback carries a call id,
    # so nothing in the current context says which of the two the caller
    # means. Guessing by recency is what used to write one request's
    # completion onto the other's span, so peek must answer None.
    llm_older = tracer.start_span(
        "llm.call", context=set_span_in_context(agent_a, otel_context.get_current()),
        kind=SpanKind.CLIENT,
    )
    llm_older.otel_llm_state = LlmSpanState(span=llm_older, start_ns=2_000)

    llm_newer = tracer.start_span(
        "llm.call", context=set_span_in_context(agent_a, otel_context.get_current()),
        kind=SpanKind.CLIENT,
    )
    llm_newer.otel_llm_state = LlmSpanState(span=llm_newer, start_ns=3_000)

    set_current_agent_span(agent_a)
    # llm_a is still open under agent_a too, so three candidates share the parent.
    assert tracker.peek_current_llm_span() is None, (
        "an ambiguous parent match must not be resolved by guessing"
    )

    # Once only one candidate is left, the parent match is unambiguous again.
    llm_newer.end()
    llm_older.end()
    peek = tracker.peek_current_llm_span()
    assert peek is not None and peek.context.span_id == llm_a.context.span_id

    llm_a.end()
    llm_b.end()
    agent_a.end()
    agent_b.end()
    set_current_agent_span(None)
    remove_team_span("test_team")


@pytest.mark.asyncio
async def test_concurrent_llm_requests_never_cross_write(
    in_memory_exporter: InMemorySpanExporter,
) -> None:
    """Two LLM requests in flight at once each keep their own llm.call span.

    This is the image-modality probe against a member's streaming call. The
    probe runs in a detached background task that inherited the member's agent
    span, so both spans hang off the same parent. It opens *first* and answers
    while the member's call is still streaming — so at the moment the probe's
    completion arrives, the most recently opened span in the trace is the
    member's. Resolving "the most recently opened llm.call span" therefore
    wrote the probe's one-word answer onto the member's span.

    Matching on the LLM call id instead keeps each request on its own span, and
    the assertions below pin prompt against completion on both.
    """
    from openjiuwen.agent_teams.observability.span_context import (
        remove_team_span,
        set_current_agent_span,
    )
    from openjiuwen.agent_teams.observability.setup import get_tracer
    from openjiuwen.core.foundation.llm.call_scope import LlmCallScope
    from opentelemetry.trace import SpanKind, set_span_in_context

    fw = Runner.callback_framework
    team_span = _create_team_span("test_team")
    agent_span = get_tracer("test").start_span(
        "agent.member.task_iteration.1",
        context=set_span_in_context(team_span),
        kind=SpanKind.INTERNAL,
    )
    set_current_agent_span(agent_span)

    member_messages = [{"role": "user", "content": "Compute 6 * 7."}]
    probe_messages = [{"role": "user", "content": "What color is this image?"}]

    probe_opened = asyncio.Event()
    member_streaming = asyncio.Event()
    probe_finished = asyncio.Event()

    async def _probe_call() -> None:
        # The probe inherits the member's agent span through the context copy
        # asyncio.create_task takes — exactly how schedule_image_support_probe
        # lands its background task.
        with LlmCallScope():
            await fw.trigger(
                LLMCallEvents.LLM_INVOKE_INPUT,
                messages=probe_messages,
                model="member-llm",
            )
            probe_opened.set()
            # The member's call opens while the probe is in flight, which is
            # what makes "most recently opened" the wrong answer below.
            await member_streaming.wait()
            await fw.trigger(
                LLMCallEvents.LLM_OUTPUT,
                messages=probe_messages,
                response="red",
                usage=_FakeUsage(input_tokens=9, output_tokens=1, total_tokens=10),
            )
        probe_finished.set()

    async def _member_call() -> None:
        with LlmCallScope():
            await fw.trigger(
                LLMCallEvents.LLM_STREAM_INPUT,
                messages=member_messages,
                model="member-llm",
            )
            await fw.trigger(
                LLMCallEvents.LLM_STREAM_OUTPUT,
                messages=member_messages,
                result=_FakeChunk(content="4"),
            )
            member_streaming.set()
            await probe_finished.wait()
            await fw.trigger(
                LLMCallEvents.LLM_STREAM_OUTPUT,
                messages=member_messages,
                result=_FakeChunk(content="2"),
            )
            await fw.trigger(
                LLMCallEvents.LLM_OUTPUT,
                messages=member_messages,
                response="42",
                usage=_FakeUsage(input_tokens=100, output_tokens=1, total_tokens=101),
            )

    probe_task = asyncio.get_running_loop().create_task(_probe_call())
    await probe_opened.wait()
    member_task = asyncio.get_running_loop().create_task(_member_call())
    await asyncio.gather(member_task, probe_task)

    set_current_agent_span(None)
    agent_span.end()
    remove_team_span("test_team")
    team_span.end()

    llm_spans = _spans_by_name(in_memory_exporter, "llm.call")
    assert len(llm_spans) == 2, f"expected one span per request, got {len(llm_spans)}"

    by_prompt = {_prompt_messages(s)[0]["content"]: s for s in llm_spans}
    assert set(by_prompt) == {"Compute 6 * 7.", "What color is this image?"}

    member_span = by_prompt["Compute 6 * 7."]
    probe_span = by_prompt["What color is this image?"]

    assert _completion_text(member_span) == "42"
    assert _attr(member_span, "gen_ai.usage.total_tokens") == 101
    assert _completion_text(probe_span) == "red"
    assert _attr(probe_span, "gen_ai.usage.total_tokens") == 10

    # Both spans carry the id their request ran under, and the two differ.
    member_id = _attr(member_span, "gen_ai.request.id")
    probe_id = _attr(probe_span, "gen_ai.request.id")
    assert member_id and probe_id and member_id != probe_id


@pytest.mark.asyncio
async def test_stream_callbacks_resolve_across_per_frame_task_hops(
    in_memory_exporter: InMemorySpanExporter,
) -> None:
    """A stream driven through ``asyncio.wait_for`` still lands on its own span.

    ``Model.stream`` pulls every frame through ``wait_for``, so each chunk
    callback runs in a fresh task with a *copied* context. The call id has to
    survive that hop, otherwise the chunk and completion callbacks fall back to
    guessing — which is where a second open request gets robbed.
    """
    from openjiuwen.agent_teams.observability.span_context import (
        remove_team_span,
        set_current_agent_span,
    )
    from openjiuwen.agent_teams.observability.setup import get_tracer
    from openjiuwen.core.foundation.llm.call_scope import LlmCallScope
    from opentelemetry.trace import SpanKind, set_span_in_context

    fw = Runner.callback_framework
    team_span = _create_team_span("test_team")
    agent_span = get_tracer("test").start_span(
        "agent.member.task_iteration.1",
        context=set_span_in_context(team_span),
        kind=SpanKind.INTERNAL,
    )
    set_current_agent_span(agent_span)

    messages = [{"role": "user", "content": "stream please"}]

    with LlmCallScope():
        await fw.trigger(LLMCallEvents.LLM_STREAM_INPUT, messages=messages, model="member-llm")
        # A second request opened after this stream and left in flight under
        # the same agent span. It is the more recently opened of the two, so a
        # resolver that guesses by recency sends this stream's chunks and
        # completion to it instead.
        with LlmCallScope():
            await fw.trigger(
                LLMCallEvents.LLM_INVOKE_INPUT,
                messages=[{"role": "user", "content": "other"}],
            )
        for delta in ("4", "2"):
            await asyncio.wait_for(
                fw.trigger(LLMCallEvents.LLM_STREAM_OUTPUT, messages=messages, result=_FakeChunk(content=delta)),
                timeout=5,
            )
        await asyncio.wait_for(
            fw.trigger(LLMCallEvents.LLM_OUTPUT, messages=messages, response="42"),
            timeout=5,
        )

    set_current_agent_span(None)
    agent_span.end()
    remove_team_span("test_team")
    team_span.end()

    finished = [
        s for s in _spans_by_name(in_memory_exporter, "llm.call")
        if _prompt_messages(s)[0]["content"] == "stream please"
    ]
    assert len(finished) == 1
    span = finished[0]
    assert _completion_text(span) == "42"
    assert _attr(span, "gen_ai.response.time_to_first_token_ms") is not None, (
        "the first chunk callback must have reached this span"
    )


# ---------------------------------------------------------------------------
# Subagent invoke span nesting under leader iteration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_subagent_invoke_span_nests_under_leader_iteration(
    in_memory_exporter: InMemorySpanExporter,
) -> None:
    """A subagent invoke span must nest under the parent agent iteration span."""
    from openjiuwen.agent_teams.observability.span_context import (
        get_current_agent_span,
        remove_team_span,
        set_current_agent_span,
    )
    from openjiuwen.agent_teams.observability.setup import get_tracer
    from openjiuwen.extensions.observability.semconv import AT_MEMBER_NAME, AT_AGENT_NAME
    from opentelemetry.trace import SpanKind, set_span_in_context
    from openjiuwen.core.single_agent.rail.base import AgentCallbackContext

    team_span = _create_team_span("test_team")
    tracer = get_tracer("test")

    # Leader iteration span.
    leader_span = tracer.start_span(
        "agent.leader.task_iteration.1",
        context=set_span_in_context(team_span),
        kind=SpanKind.INTERNAL,
    )
    leader_span.set_attribute(AT_MEMBER_NAME, "leader")
    leader_span.set_attribute(AT_AGENT_NAME, "leader")
    set_current_agent_span(leader_span)

    # Simulate ObservabilityRail.before_invoke for a subagent (enable_task_loop=False).
    rail = _TeamRails()
    ctx = AgentCallbackContext(
        inputs=type("In", (), {"query": "list files"})(),
        agent=type("A", (), {
            "member_name": "explore_agent",
            "team_name": "test_team",
            "deep_config": type("DC", (), {"enable_task_loop": False})(),
            "card": type("C", (), {"name": "explore_agent"})(),
            "role": None,
        })(),
        exception=None,
    )
    await rail.before_invoke(ctx)

    # Verify invoke span nests under leader iteration.
    invoke_span = get_current_agent_span()
    assert invoke_span is not None
    assert ".invoke" in invoke_span.name
    assert invoke_span.parent is not None
    assert invoke_span.parent.span_id == leader_span.context.span_id, (
        "subagent invoke parent should be leader iteration"
    )

    # after_invoke restores the parent agent span.
    await rail.after_invoke(ctx)
    restored = get_current_agent_span()
    assert restored is not None and restored.context.span_id == leader_span.context.span_id

    set_current_agent_span(None)
    leader_span.end()
    remove_team_span("test_team")


# ---------------------------------------------------------------------------
# Ambient root span: hosts whose root span is unreachable via the ContextVar
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ambient_root_span_keeps_llm_span_findable_across_tasks(
    in_memory_exporter: InMemorySpanExporter,
) -> None:
    """LLM callbacks fired from a context without the ContextVar still close the span.

    A single-agent host opens its root span per request while the agent runs in
    a task created earlier, which never inherits ``_team_span_ctx``. With the
    root span registered as ambient, the tracker still resolves the trace, so
    ``LLM_OUTPUT`` finds the open ``llm.call`` span and writes its completion
    instead of leaving it to the orphan sweep.
    """
    import contextvars

    from openjiuwen.agent_teams.observability import (
        clear_ambient_team_span,
        set_ambient_team_span,
    )
    from openjiuwen.agent_teams.observability.setup import get_tracer

    fw = Runner.callback_framework
    # Snapshot a context taken before the root span exists — the supervisor task.
    supervisor_ctx = contextvars.copy_context()

    root_span = get_tracer("test").start_span(name="agent.code.normal.sess-1")
    set_ambient_team_span(root_span)

    async def _agent_side() -> None:
        await fw.trigger(
            LLMCallEvents.LLM_STREAM_INPUT,
            messages=[{"role": "user", "content": "ping"}],
            model="fake-llm-1",
        )
        await fw.trigger(LLMCallEvents.LLM_OUTPUT, response="pong")

    try:
        task = asyncio.get_running_loop().create_task(
            _agent_side(), context=supervisor_ctx
        )
        await task
    finally:
        root_span.end()
        clear_ambient_team_span()

    llm_spans = _spans_by_name(in_memory_exporter, "llm.call")
    assert llm_spans, "no llm.call span captured"
    span = llm_spans[0]
    assert span.parent is not None
    assert span.parent.span_id == root_span.context.span_id
    assert _completion_text(span) == "pong"
    assert _attr(span, LANGFUSE_OBSERVATION_OUTPUT), "llm span exported without output"


@pytest.mark.asyncio
async def test_flush_spares_a_non_team_named_root_span(
    in_memory_exporter: InMemorySpanExporter,
) -> None:
    """The trace's root span is spared by identity, not by a ``team.`` name prefix.

    A host whose root span is named after its mode and session used to be swept
    up as a leaked child: reported as an ORPHAN, force-ended by the tracker, and
    ended a second time by its actual owner.
    """
    from openjiuwen.agent_teams.observability import (
        clear_ambient_team_span,
        set_ambient_team_span,
    )
    from opentelemetry import context as otel_context
    from opentelemetry.trace import set_span_in_context

    from openjiuwen.agent_teams.observability.setup import get_tracer
    from openjiuwen.agent_teams.observability.span_context import flush_child_spans

    tracer = get_tracer("test")
    root_span = tracer.start_span(name="agent.code.normal.sess-1")
    set_ambient_team_span(root_span)
    child = tracer.start_span(
        name="tool.bash",
        context=set_span_in_context(root_span, otel_context.get_current()),
    )

    try:
        flush_child_spans()
        assert root_span.is_recording(), "root span must survive the child flush"
        assert not child.is_recording(), "leaked child span must be closed"
    finally:
        if root_span.is_recording():
            root_span.end()
        clear_ambient_team_span()


@pytest.mark.asyncio
async def test_subagent_invoke_nests_under_the_dispatching_tool_span(
    in_memory_exporter: InMemorySpanExporter,
) -> None:
    """A sub-agent runs inside the tool call that dispatched it, so it nests there.

    Before this, the ``agent.<type>.invoke`` span was opened directly under the
    dispatching agent, leaving it a sibling of the ``tool.task`` span whose
    execution actually contains it.
    """
    from opentelemetry.trace import set_span_in_context

    from openjiuwen.agent_teams.observability.setup import get_tracer
    from openjiuwen.agent_teams.observability.span_context import (
        get_current_agent_span,
        remove_team_span,
        set_current_agent_span,
    )
    from openjiuwen.core.single_agent.rail.base import AgentCallbackContext

    fw = Runner.callback_framework
    team_span = _create_team_span("test_team")

    # The dispatching agent's own span, then the task tool call it makes.
    agent_span = get_tracer("test").start_span(
        "agent.leader.task_iteration.1",
        context=set_span_in_context(team_span),
        kind=SpanKind.INTERNAL,
    )
    set_current_agent_span(agent_span)
    await fw.trigger(
        ToolCallEvents.TOOL_CALL_STARTED,
        tool_name="task",
        tool_id="call-1",
        inputs={"subagent_type": "explore_agent"},
    )

    rail = _TeamRails()
    ctx = AgentCallbackContext(
        inputs=type("In", (), {"query": "list files"})(),
        agent=type("A", (), {
            "member_name": "explore_agent",
            "team_name": "test_team",
            "deep_config": type("DC", (), {"enable_task_loop": False})(),
            "card": type("C", (), {"name": "explore_agent"})(),
            "role": None,
        })(),
        exception=None,
    )
    await rail.before_invoke(ctx)
    invoke_span = get_current_agent_span()
    await rail.after_invoke(ctx)

    await fw.trigger(ToolCallEvents.TOOL_CALL_FINISHED, tool_name="task", result="ok")
    set_current_agent_span(None)
    agent_span.end()
    remove_team_span("test_team")

    tool_spans = _spans_by_name(in_memory_exporter, "tool.task")
    assert tool_spans, "no tool.task span captured"
    assert invoke_span is not None
    assert invoke_span.parent is not None
    assert invoke_span.parent.span_id == tool_spans[0].context.span_id, (
        "subagent invoke span must nest under the dispatching tool span"
    )


@pytest.mark.asyncio
async def test_subagent_without_team_name_still_gets_an_agent_span(
    in_memory_exporter: InMemorySpanExporter,
) -> None:
    """A harness-built sub-agent carries no team, and must still be traced.

    ``team_name`` only labels the span. Gating on it left every sub-agent the
    harness creates without an agent tier, so its llm/tool spans attached to
    the dispatching agent's span as if that agent had made the calls.
    """
    from opentelemetry.trace import set_span_in_context

    from openjiuwen.agent_teams.observability.setup import get_tracer
    from openjiuwen.agent_teams.observability.span_context import (
        get_current_agent_span,
        remove_team_span,
        set_current_agent_span,
    )
    from openjiuwen.core.single_agent.rail.base import AgentCallbackContext

    team_span = _create_team_span("test_team")
    agent_span = get_tracer("test").start_span(
        "agent.leader.task_iteration.1",
        context=set_span_in_context(team_span),
        kind=SpanKind.INTERNAL,
    )
    set_current_agent_span(agent_span)

    rail = _TeamRails()
    ctx = AgentCallbackContext(
        inputs=type("In", (), {"query": "list files"})(),
        agent=type("A", (), {
            "team_name": "",  # harness sub-agents have no team
            "deep_config": type("DC", (), {"enable_task_loop": False})(),
            "card": type("C", (), {"name": "explore_agent"})(),
            "role": None,
        })(),
        exception=None,
    )
    await rail.before_invoke(ctx)
    invoke_span = get_current_agent_span()
    await rail.after_invoke(ctx)

    set_current_agent_span(None)
    agent_span.end()
    remove_team_span("test_team")

    assert invoke_span is not None and invoke_span is not agent_span
    assert invoke_span.name == "agent.explore_agent.invoke"
    assert invoke_span.parent is not None
    assert invoke_span.parent.span_id == agent_span.context.span_id


@pytest.mark.asyncio
async def test_iterations_nest_under_the_invoke_span_of_the_same_agent(
    in_memory_exporter: InMemorySpanExporter,
) -> None:
    """One invoke, N iterations — the rounds belong under the request, not beside it.

    Both hooks fire for an agent whose ``enable_task_loop`` the rail reads as
    false while the loop still runs. They used to produce sibling spans under
    the team span, the invoke one empty.
    """
    from openjiuwen.agent_teams.observability.span_context import remove_team_span
    from openjiuwen.core.single_agent.rail.base import AgentCallbackContext

    _create_team_span("test_team")

    agent = type("A", (), {
        "team_name": "test_team",
        "deep_config": type("DC", (), {"enable_task_loop": False})(),
        "card": type("C", (), {"name": "main_agent"})(),
        "role": None,
    })()

    def _ctx() -> AgentCallbackContext:
        # The runtime hands each hook its own callback context.
        return AgentCallbackContext(
            inputs=type("In", (), {
                "query": "q", "result": "r", "iteration": 1,
                "is_follow_up": False, "loop_event": None,
            })(),
            agent=agent,
            exception=None,
        )

    rail = _TeamRails()
    invoke_ctx, iter_ctx = _ctx(), _ctx()
    await rail.before_invoke(invoke_ctx)
    await rail.before_task_iteration(iter_ctx)
    await rail.after_task_iteration(iter_ctx)
    await rail.after_invoke(invoke_ctx)
    remove_team_span("test_team")

    invoke_spans = _spans_by_name(in_memory_exporter, "agent.main_agent.invoke")
    iter_spans = _spans_by_name(in_memory_exporter, "agent.main_agent.task_iteration.1")
    assert invoke_spans and iter_spans
    assert iter_spans[0].parent is not None
    assert iter_spans[0].parent.span_id == invoke_spans[0].context.span_id
    # The invoke span must survive the iteration's stale-span drain.
    assert invoke_spans[0].end_time >= iter_spans[0].end_time


def test_usage_keys_are_disjoint_for_langfuse_but_semconv_for_otlp() -> None:
    """Token subsets are carved out only for the backend that sums usage keys.

    Langfuse counts every ``gen_ai.usage.*`` key as its own category, so a
    cached prefix reported beside the full prompt count is charged twice — the
    trace total on a long agent run came out well above what the provider
    actually billed. Plain OTLP consumers read ``prompt_tokens`` per semconv
    (all input tokens), so nothing is subtracted for them.
    """
    from types import SimpleNamespace

    from openjiuwen.extensions.observability.callback_handler import (
        OtelCallbackHandler,
    )
    from openjiuwen.extensions.observability.span_context import (
        LlmSpanState,
    )

    usage = _FakeUsage(
        input_tokens=1000,
        output_tokens=100,
        total_tokens=1100,
        cache_read_tokens=900,
        reasoning_tokens=40,
    )

    def _recorded(backend: str) -> dict[str, Any]:
        written: dict[str, Any] = {}
        span = SimpleNamespace(
            attributes={},
            set_attribute=lambda key, value: written.update({key: value}),
        )
        handler = OtelCallbackHandler(
            ObservabilityConfig(enabled=True, backend=backend),
            tracer=MagicMock(),
        )
        handler._record_usage_attrs(LlmSpanState(span=span, start_ns=0), usage)
        return written

    langfuse = _recorded("langfuse")
    assert langfuse["gen_ai.usage.prompt_tokens"] == 100  # 1000 - 900 cached
    assert langfuse["gen_ai.usage.completion_tokens"] == 60  # 100 - 40 reasoning
    assert langfuse["gen_ai.usage.cache_read.input_tokens"] == 900
    assert langfuse["gen_ai.usage.reasoning_tokens"] == 40
    assert (
        langfuse["gen_ai.usage.prompt_tokens"]
        + langfuse["gen_ai.usage.completion_tokens"]
        + langfuse["gen_ai.usage.cache_read.input_tokens"]
        + langfuse["gen_ai.usage.reasoning_tokens"]
    ) == langfuse["gen_ai.usage.total_tokens"] == 1100

    otlp = _recorded("otlp")
    assert otlp["gen_ai.usage.prompt_tokens"] == 1000
    assert otlp["gen_ai.usage.completion_tokens"] == 100


def test_usage_subset_larger_than_its_parent_is_left_alone() -> None:
    """A provider counting reasoning outside the completion keeps its raw numbers.

    Subtracting there would invent a count rather than report one.
    """
    from types import SimpleNamespace

    from openjiuwen.extensions.observability.callback_handler import (
        OtelCallbackHandler,
    )
    from openjiuwen.extensions.observability.span_context import (
        LlmSpanState,
    )

    written: dict[str, Any] = {}
    span = SimpleNamespace(
        attributes={},
        set_attribute=lambda key, value: written.update({key: value}),
    )
    handler = OtelCallbackHandler(
        ObservabilityConfig(enabled=True, backend="langfuse"), tracer=MagicMock()
    )
    handler._record_usage_attrs(
        LlmSpanState(span=span, start_ns=0),
        _FakeUsage(
            input_tokens=10, output_tokens=5, total_tokens=15,
            cache_read_tokens=0, reasoning_tokens=9,  # > completion
        ),
    )

    assert written["gen_ai.usage.completion_tokens"] == 5
    assert written["gen_ai.usage.reasoning_tokens"] == 9


@pytest.mark.asyncio
async def test_non_streaming_reasoning_span_sits_at_the_call_start(
    in_memory_exporter: InMemorySpanExporter,
) -> None:
    """A non-streaming call has no reasoning timing, and must not fake one.

    Reasoning time is measured from stream chunks. A sub-agent dispatched via
    ``invoke`` produces none, and the span used to be created at finalize time —
    zero-length at the *end* of the llm.call, after the answer it preceded.
    """
    fw = Runner.callback_framework
    _create_team_span("test_team")

    messages = [{"role": "user", "content": "Compute 6 * 7."}]
    await fw.trigger(LLMCallEvents.LLM_INVOKE_INPUT, messages=messages, model="fake-llm-1")
    await fw.trigger(
        LLMCallEvents.LLM_INVOKE_OUTPUT,
        messages=messages,
        result=_FakeAssistantMessage(
            content="42",
            reasoning_content="Six times seven.",
            finish_reason="stop",
            usage=_FakeUsage(reasoning_tokens=5),
        ),
    )

    llm_spans = _spans_by_name(in_memory_exporter, "llm.call")
    reasoning_spans = _spans_by_name(in_memory_exporter, "llm.reasoning")
    assert llm_spans and reasoning_spans
    call, reasoning = llm_spans[0], reasoning_spans[0]

    assert reasoning.start_time == call.start_time
    assert reasoning.end_time == call.start_time
    assert _attr(reasoning, "gen_ai.reasoning.duration_ms") is None
    assert _attr(reasoning, "gen_ai.reasoning.timing") == "unmeasured: non-streaming call"
    assert _attr(reasoning, "langfuse.observation.output") == "Six times seven."


# ---------------------------------------------------------------------------
# rail split: agent tier vs team contribution
# ---------------------------------------------------------------------------


def test_team_rail_runs_before_the_agent_rail():
    """The contribution must be parked before the span it decorates exists.

    Higher priority runs first in every hook chain, so this ordering is what
    makes the ctx.extra handoff work in the before hooks — and it is the whole
    reason the team layer needs no subclass of the agent rail.
    """
    assert TeamObservabilityRail.priority > AgentObservabilityRail.priority


def test_legacy_observability_rail_keeps_the_combined_callback_surface():
    """The old public class remains a working facade over both new rails."""
    facade = ObservabilityRail()

    expected_events = (
        TeamObservabilityRail().get_callbacks().keys()
        | AgentObservabilityRail().get_callbacks().keys()
    )

    assert facade.get_callbacks().keys() == expected_events


@pytest.mark.asyncio
async def test_agent_rail_alone_produces_a_span_with_no_team_identity(in_memory_exporter):
    """The agent tier is team-agnostic — ``agentteam.*`` comes from the team rail."""
    from openjiuwen.core.single_agent.rail.base import (
        AgentCallbackContext,
        TaskIterationInputs,
    )

    _create_team_span("test_team")
    mock_agent = MagicMock()
    mock_agent.team_name = "test_team"
    mock_agent.member_name = "leader"

    rail = AgentObservabilityRail()
    ctx = AgentCallbackContext(
        agent=mock_agent,
        inputs=TaskIterationInputs(iteration=1, query="hello", loop_event=None),
    )
    await rail.before_task_iteration(ctx)
    await rail.after_task_iteration(ctx)

    spans = _spans_by_name(in_memory_exporter, "agent.leader.task_iteration.1")
    assert len(spans) == 1
    assert not [key for key in spans[0].attributes if key.startswith("agentteam.")]


@pytest.mark.asyncio
async def test_the_pair_puts_the_team_identity_back_on_the_same_span(in_memory_exporter):
    """Mounted together, the team block lands on the agent rail's span."""
    from openjiuwen.core.single_agent.rail.base import (
        AgentCallbackContext,
        TaskIterationInputs,
    )

    _create_team_span("test_team")
    mock_agent = MagicMock()
    mock_agent.team_name = "test_team"
    mock_agent.member_name = "leader"

    rails = _TeamRails()
    ctx = AgentCallbackContext(
        agent=mock_agent,
        inputs=TaskIterationInputs(iteration=1, query="hello", loop_event=None),
    )
    await rails.before_task_iteration(ctx)
    ctx.inputs.result = "done"
    await rails.after_task_iteration(ctx)

    span = _spans_by_name(in_memory_exporter, "agent.leader.task_iteration.1")[0]
    assert span.attributes[AT_AGENT_ID] == "test_team_leader"
    assert span.attributes[AT_MEMBER_NAME] == "leader"
    assert span.attributes[LANGFUSE_OBSERVATION_INPUT] == "hello"
    assert span.attributes[AT_AGENT_OUTPUT] == "done"


def test_both_rails_are_reachable_through_their_declared_element_names(in_memory_exporter):
    """The mount wiring is what makes the split invisible to a team member.

    ``core.observability`` is a harness builtin (the agent span) and
    ``core.team.observability`` is the team contribution; the configurator
    mounts the pair, so a member spec resolving only one of them would silently
    lose either its agent spans or its team identity.
    """
    from openjiuwen.agent_teams.rails.registration import (
        ensure_harness_elements_registered,
    )
    from openjiuwen.harness.schema.deep_agent_spec import RailSpec

    ensure_harness_elements_registered()

    agent_rail = RailSpec(type="core.observability").build(language="en")
    team_rail = RailSpec(type="core.team.observability").build(language="en")

    assert isinstance(agent_rail, AgentObservabilityRail)
    assert isinstance(team_rail, TeamObservabilityRail)


def test_neither_rail_is_built_while_observability_is_off():
    """Both providers are safe unconditional additions to any spec."""
    from openjiuwen.agent_teams.rails.registration import (
        ensure_harness_elements_registered,
    )
    from openjiuwen.harness.schema.deep_agent_spec import RailSpec

    ensure_harness_elements_registered()

    assert RailSpec(type="core.observability").build(language="en") is None
    assert RailSpec(type="core.team.observability").build(language="en") is None


def test_a_subagent_spec_gets_the_agent_rail_only(in_memory_exporter):
    """A sub-agent is dispatched work, not a member — no team identity on it.

    Its ``agentteam.member.name`` would be the sub-agent *type*, asserting a
    membership it does not have. Team attribution stays structural: the
    sub-agent span nests under the dispatching member's span.
    """
    from openjiuwen.agent_teams.rails.subagent_elements import (
        _attach_observability_rail,
    )

    spec = SimpleNamespace(rails=[])
    _attach_observability_rail(spec)

    assert [type(rail) for rail in spec.rails] == [AgentObservabilityRail]

    # Idempotent: wrapping the same spec twice must not stack rails.
    _attach_observability_rail(spec)
    assert len(spec.rails) == 1


@pytest.mark.asyncio
async def test_injected_system_turns_stay_in_the_chat_history(
    in_memory_exporter: InMemorySpanExporter,
) -> None:
    """gen_ai.system_instructions is for instructions given outside the history.

    The stable system prompt qualifies; a prompt-attachment snapshot written
    into the conversation does not, and keeps its own message boundary and
    history marker inside gen_ai.input.messages.
    """
    fw = Runner.callback_framework
    _create_team_span("test_team")

    messages = [
        {"role": "system", "content": "You are helpful."},
        {"role": "user", "content": "go"},
        {
            "role": "system",
            "content": "dynamic context",
            "metadata": {
                "_openjiuwen_prompt_attachment_history": True,
                "mode": "snapshot",
            },
        },
    ]
    await fw.trigger(LLMCallEvents.LLM_INVOKE_INPUT, messages=messages, model="fake-llm-1")
    await fw.trigger(
        LLMCallEvents.LLM_OUTPUT,
        messages=messages,
        response="ok",
        usage=_FakeUsage(),
    )

    span = _spans_by_name(in_memory_exporter, "llm.call")[0]

    instructions = json.loads(_attr(span, "gen_ai.system_instructions"))
    assert [part["content"] for part in instructions] == ["You are helpful."]

    recorded = json.loads(_attr(span, "gen_ai.input.messages"))
    assert [message["role"] for message in recorded] == ["user", "system"]
    assert recorded[1]["openjiuwen"] == {
        "kind": "prompt_attachment_history",
        "mode": "snapshot",
    }


@pytest.mark.asyncio
async def test_team_agent_execution_scope_binds_leader_subject(in_memory_exporter):
    """The leader's invoke binds an ExecutionSubject stamped on its agent span."""
    from openjiuwen.agent_teams.agent.team_agent import TeamAgent
    from openjiuwen.agent_teams.schema.team import TeamRole
    from openjiuwen.extensions.observability.semconv import (
        OJ_AGENT_MODE,
        OJ_EXECUTION_SUBJECT_ID,
        OJ_EXECUTION_SUBJECT_KIND,
        OJ_EXECUTION_SUBJECT_DISPLAY_NAME,
        OJ_TEAM_ID,
        OJ_TEAM_NAME,
    )

    _create_team_span("test_team")
    session = SimpleNamespace(get_session_id=lambda: "session-1")

    card = MagicMock()
    card.name = "leader"
    card.id = "leader"
    agent = TeamAgent(card)
    # Configure the member identity through the real runtime context so the
    # read-only configurator properties resolve naturally.
    from openjiuwen.agent_teams.agent.blueprint import TeamAgentBlueprint
    from openjiuwen.agent_teams.schema.team import TeamRuntimeContext, TeamSpec

    ctx = TeamRuntimeContext(
        role=TeamRole.LEADER,
        member_name="leader",
        display_name="Team Leader",
    )
    ctx.team_spec = TeamSpec(
        team_name="test_team",
        display_name="Test Team",
    )
    object.__setattr__(
        agent._configurator,
        "_blueprint",
        TeamAgentBlueprint(card=card, spec=MagicMock(), ctx=ctx, language="en"),
    )

    subject = agent.observability_execution_subject("session-1")
    assert subject.subject_id == "team-member:session-1:test_team:leader"
    assert subject.display_name == "Team Leader"
    assert subject.kind == "team_leader"

    with agent._observability_execution_scope(session):
        from openjiuwen.core.single_agent.rail.base import (
            AgentCallbackContext,
            TaskIterationInputs,
        )
        from openjiuwen.harness.observability.rail import AgentObservabilityRail

        mock_agent = MagicMock()
        mock_agent.team_name = "test_team"
        mock_agent.member_name = "leader"
        rail = AgentObservabilityRail()
        ctx = AgentCallbackContext(
            agent=mock_agent,
            inputs=TaskIterationInputs(iteration=1, query="hello", loop_event=None),
        )
        await rail.before_task_iteration(ctx)
        await rail.after_task_iteration(ctx)

    spans = _spans_by_name(in_memory_exporter, "agent.leader.task_iteration.1")
    assert len(spans) == 1
    attrs = dict(spans[0].attributes)
    assert attrs.get(OJ_EXECUTION_SUBJECT_KIND) == "team_leader"
    assert attrs.get(OJ_EXECUTION_SUBJECT_ID) == "team-member:session-1:test_team:leader"
    assert attrs.get(OJ_EXECUTION_SUBJECT_DISPLAY_NAME) == "Team Leader"
    # The member agent span carries the subject block; OJ_TEAM_* and the team
    # mode stamp live on the team root span created by get_or_create_team_span.


def test_team_span_carries_mode_and_team_identity_attributes(in_memory_exporter):
    """The team root span records agent mode and Team identity for routing."""
    from openjiuwen.extensions.observability.semconv import (
        OJ_AGENT_MODE,
        OJ_TEAM_ID,
        OJ_TEAM_NAME,
        OJ_TEAM_SESSION_ID,
        OJ_SESSION_ID,
    )
    from openjiuwen.agent_teams.context import set_session_id, reset_session_id

    token = set_session_id("session-1")
    try:
        _create_team_span("test_team")
    finally:
        reset_session_id(token)

    from openjiuwen.agent_teams.observability.span_context import finalize_trace

    finalize_trace("test_team")

    spans = _spans_by_name(in_memory_exporter, "team.test_team")
    assert len(spans) >= 1
    attrs = dict(spans[-1].attributes)
    assert attrs.get(OJ_AGENT_MODE) == "team"
    assert attrs.get(OJ_TEAM_ID) == "test_team"
    assert attrs.get(OJ_TEAM_NAME) == "test_team"
    assert attrs.get(OJ_TEAM_SESSION_ID) == "session-1"
    assert attrs.get(OJ_SESSION_ID) == "session-1"


def test_team_span_stamps_parent_session_lineage(in_memory_exporter):
    """get_or_create_team_span(parent_session_id=...) 必须在 team 根 span 上
    落 openjiuwen.session.parent_id（空白规整后上报），让 team trace 能回连
    发起它的主会话 trace。"""
    from openjiuwen.agent_teams.observability.span_context import (
        finalize_trace,
        get_or_create_team_span,
    )
    from openjiuwen.agent_teams.observability.setup import get_tracer
    from openjiuwen.agent_teams.context import set_session_id, reset_session_id
    from openjiuwen.extensions.observability.semconv import OJ_SESSION_PARENT_ID

    token = set_session_id("lineage-team-sess")
    try:
        get_or_create_team_span(
            "lineage_team",
            get_tracer("openjiuwen.agent_teams.observability"),
            parent_session_id="  sess-main  ",
        )
    finally:
        reset_session_id(token)

    finalize_trace("lineage_team")

    spans = _spans_by_name(in_memory_exporter, "team.lineage_team")
    assert len(spans) >= 1
    attrs = dict(spans[-1].attributes)
    assert attrs.get(OJ_SESSION_PARENT_ID) == "sess-main"


def test_team_span_omits_parent_session_when_not_reported(in_memory_exporter):
    """parent_session_id 为空 = 未上报：属性必须缺失，不写空串。"""
    from openjiuwen.agent_teams.observability.span_context import (
        finalize_trace,
        get_or_create_team_span,
    )
    from openjiuwen.agent_teams.observability.setup import get_tracer
    from openjiuwen.agent_teams.context import set_session_id, reset_session_id
    from openjiuwen.extensions.observability.semconv import OJ_SESSION_PARENT_ID

    token = set_session_id("lineage-omit-sess")
    try:
        get_or_create_team_span(
            "lineage_omit_team",
            get_tracer("openjiuwen.agent_teams.observability"),
            parent_session_id="",
        )
    finally:
        reset_session_id(token)

    finalize_trace("lineage_omit_team")

    spans = _spans_by_name(in_memory_exporter, "team.lineage_omit_team")
    assert len(spans) >= 1
    attrs = dict(spans[-1].attributes)
    assert OJ_SESSION_PARENT_ID not in attrs


def test_runner_attaches_parent_session_from_build_context_request_metadata(monkeypatch):
    """评审 P2 回归：``BuildContext.request_metadata`` 是本仓 BuildContext 的
    显式字段；runner 必须读取 spec.build_context.request_metadata['parent_session_id']
    并传给 get_or_create_team_span，血缘不允许静默空转。"""
    import openjiuwen.agent_teams.observability as team_observability_module
    import openjiuwen.agent_teams.observability.setup as observability_setup_module
    import openjiuwen.agent_teams.observability.span_context as span_context_module
    from openjiuwen.core.runner.team_runner import _TeamRunnerMixin
    from openjiuwen.harness.schema.build_context import BuildContext

    captured: dict[str, Any] = {}

    def fake_get_or_create_team_span(team_name, tracer, parent_session_id=""):
        captured["team_name"] = team_name
        captured["parent_session_id"] = parent_session_id
        return None

    monkeypatch.setattr(team_observability_module, "is_initialized", lambda: True)
    monkeypatch.setattr(team_observability_module, "attach_to_team_agent", lambda agent: None)
    monkeypatch.setattr(span_context_module, "get_team_span", lambda *args, **kwargs: None)
    monkeypatch.setattr(span_context_module, "get_or_create_team_span", fake_get_or_create_team_span)
    monkeypatch.setattr(observability_setup_module, "get_tracer", lambda instrumenting_name: None)

    agent = SimpleNamespace(team_name="lineage_team")
    spec = SimpleNamespace(
        build_context=BuildContext(request_metadata={"parent_session_id": " sess-main "}),
    )
    _TeamRunnerMixin._maybe_attach_observability(agent, spec)

    assert captured["team_name"] == "lineage_team"
    assert captured["parent_session_id"] == "sess-main"

    # 原生 BuildContext（未填 request_metadata）：传空串，属性按「未上报」省略。
    captured.clear()
    spec_plain = SimpleNamespace(build_context=BuildContext())
    _TeamRunnerMixin._maybe_attach_observability(agent, spec_plain)
    assert captured["parent_session_id"] == ""
