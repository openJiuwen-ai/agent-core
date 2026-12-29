# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ReActAgent's model stream controls: typed update frames, stopping an answer partway,
and the restart notice before a model call is asked again.

The model is a real Responses-mode ``Model`` whose HTTP transport plays scripted SSE
replies, one per request; ``faulty_stream`` from ``tests.unit_tests.fixtures.fake_llm_servers``
breaks them on purpose.
"""
import asyncio
import json
import uuid
from typing import Any, Optional
from unittest.mock import AsyncMock

import httpx
import pytest

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import BaseError, build_error
from openjiuwen.core.foundation.llm import (
    LLMApiMode,
    Model,
    ModelClientConfig,
    ModelRequestConfig,
    ModelStreamEvent,
    ModelStreamEventKind,
)
from openjiuwen.core.foundation.llm.schema.message_chunk import AssistantMessageChunk
from openjiuwen.core.foundation.llm.utils.responses_transport import OpenAIAccountResponsesTransport
from openjiuwen.core.runner import Runner
from openjiuwen.core.single_agent import AgentCard, ReActAgent, ReActAgentConfig
from openjiuwen.core.single_agent.rail.base import AgentRail, AgentTerminationReason
from openjiuwen.core.single_agent.rail.model_backup import ModelBackupRail
from tests.unit_tests.fixtures.fake_llm_servers import StreamFault, faulty_stream

_MODEL = "gpt-5.6-luna"
_CREATED = {"type": "response.created", "response": {"id": "resp_1", "model": _MODEL, "status": "in_progress"}}
_USAGE = {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
_CALL_STARTED = [
    {
        "type": "response.output_item.added",
        "output_index": 1,
        "item": {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "get_weather", "arguments": ""},
    },
    {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "output_index": 1, "delta": '{"city":'},
    {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "output_index": 1, "delta": ' "Paris"}'},
]


def _message(*deltas: str, closed: bool = True) -> list[dict]:
    """A reply streaming one message; ``closed=False`` leaves the response open for more items."""
    item = {
        "type": "message",
        "id": "msg_1",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": "".join(deltas), "annotations": []}],
    }
    events = [_CREATED, {"type": "response.output_item.added", "output_index": 0, "item": {**item, "content": []}}]
    for delta in deltas:
        events.append({"type": "response.output_text.delta", "item_id": "msg_1", "output_index": 0, "delta": delta})
    events.append({"type": "response.output_item.done", "output_index": 0, "item": item})
    if closed:
        completed = {"id": "resp_1", "status": "completed", "output": [item], "usage": _USAGE}
        events.append({"type": "response.completed", "response": completed})
    return events


def _blocks(events: list[dict]) -> list[bytes]:
    return [f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode() for event in events]


def _scripted_model(replies: list[tuple[list[dict], Optional[StreamFault]]], **client_options: Any):
    """A Responses ``Model`` answering request N with ``replies[N]``; returns it and the request bodies."""
    bodies: list[dict] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        events, fault = replies[min(len(bodies), len(replies)) - 1]
        stream = faulty_stream(_blocks(events), fault)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=stream)

    model = Model(
        ModelClientConfig(
            client_provider="OpenAI",
            api_key="sk-test-key",
            api_base="https://api.example.test/v1",
            api_mode=LLMApiMode.Responses,
            verify_ssl=False,
            **client_options,
        ),
        ModelRequestConfig(model=_MODEL),
    )
    model._client._make_responses_transport = lambda **_: OpenAIAccountResponsesTransport(
        transport=httpx.MockTransport(handler)
    )
    return model, bodies


def _agent(llm: Any, **options: Any) -> ReActAgent:
    agent = ReActAgent(card=AgentCard(id="stream-updates-agent")).configure(
        ReActAgentConfig(
            model_config_obj=ModelRequestConfig(model=_MODEL),
            model_client_config=ModelClientConfig(
                client_provider="OpenAI", api_key="sk-test", api_base="https://mock.local/v1", verify_ssl=False
            ),
            prompt_template=[{"role": "system", "content": "You are a test assistant."}],
            **options,
        )
    )
    agent.set_llm(llm)
    return agent


def _inputs(query: str, **extra: Any) -> dict:
    """A query in a conversation of its own, so no test sees another's history."""
    return {"query": query, "conversation_id": uuid.uuid4().hex, **extra}


async def _frames(agent: ReActAgent, inputs: dict) -> list:
    await Runner.start()
    try:
        return [frame async for frame in agent.stream(inputs)]
    finally:
        await Runner.stop()


def _updates(frames: list) -> list[dict]:
    return [frame.payload["event"] for frame in frames if frame.type == "llm_stream_event"]


def _texts(frames: list) -> list[str]:
    return [frame.payload["content"] for frame in frames if frame.type == "llm_output"]


def _final(frames: list) -> dict:
    return [frame.payload for frame in frames if frame.type == "answer"][-1]


def _function_calls(body: dict) -> list[dict]:
    return [item for item in body["input"] if item.get("type") == "function_call"]


class _InspectorRail(AgentRail):
    """Runs ``on_chunk(ctx, chunk)`` for every model output chunk, as the anomaly rail's inspector does."""

    def __init__(self, on_chunk):
        super().__init__()
        self._on_chunk = on_chunk
        self.messages = []

    async def before_model_call(self, ctx):
        ctx.extra["_stream_chunk_inspectors"] = [self._on_chunk]

    async def after_invoke(self, ctx):
        self.messages = list(ctx.context.get_messages()) if ctx.context is not None else []


class _RetryOnceRail(AgentRail):
    async def on_model_exception(self, ctx):
        if ctx.retry_attempt == 0:
            ctx.request_retry()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream_model_events", [True, False], ids=["asked", "not_asked"])
async def test_update_frames_reach_callers_only_when_asked(stream_model_events):
    model, bodies = _scripted_model([(_message("Sunny", " in Paris."), None)])
    frames = await _frames(_agent(model, stream_model_events=stream_model_events), _inputs("weather?"))

    assert _texts(frames) == ["Sunny", " in Paris."]
    assert _final(frames)["output"] == "Sunny in Paris."
    assert "stream_events" not in bodies[0]
    if not stream_model_events:
        assert _updates(frames) == []
        return
    assert [update["kind"] for update in _updates(frames)] == [
        "response_started", "item_started", "text_delta", "text_delta", "item_done", "response_done",
    ]
    # Each update is one JSON-safe frame, rebuilt as the event it was; an update comes before its text.
    assert ModelStreamEvent.model_validate(_updates(frames)[2]).delta == "Sunny"
    kinds = [frame.type for frame in frames]
    assert kinds.index("llm_stream_event") < kinds.index("llm_output")


def test_empty_chunks_do_not_enter_the_update_only_branch():
    assert not AssistantMessageChunk().carries_only_stream_events()
    assert not AssistantMessageChunk(stream_events=[]).carries_only_stream_events()


@pytest.mark.asyncio
async def test_update_only_chunks_neither_count_nor_start_the_first_token_clock():
    seen = []

    class _CountRail(AgentRail):
        async def after_model_call(self, ctx):
            seen.append((ctx.extra.get("_stream_chunks_emitted"), ctx.inputs.response.usage_metadata.ttft_seconds))

    class _UpdatesThenText:
        async def stream(self, **kwargs):
            assert kwargs.get("stream_events") is True
            yield AssistantMessageChunk(stream_events=(ModelStreamEvent(kind=ModelStreamEventKind.RESPONSE_STARTED),))
            await asyncio.sleep(0.05)
            yield AssistantMessageChunk(content="hi", usage_metadata={"input_tokens": 1, "output_tokens": 2})

    agent = _agent(_UpdatesThenText(), stream_model_events=True)
    await agent.register_rail(_CountRail())
    result = await agent.invoke(_inputs("hi"), _streaming=True)

    assert result["output"] == "hi"
    [(chunks_emitted, ttft_seconds)] = seen
    assert chunks_emitted == 1
    # The clock starts at the first chunk with output, not at the update before it.
    assert ttft_seconds >= 0.04


@pytest.mark.asyncio
async def test_a_context_overflow_after_updates_only_still_gets_context_recovery():
    class _UpdatesThenOverflow:
        async def stream(self, **kwargs):
            yield AssistantMessageChunk(stream_events=(ModelStreamEvent(kind=ModelStreamEventKind.RESPONSE_STARTED),))
            raise build_error(StatusCode.MODEL_CALL_FAILED, error_msg="maximum context length exceeded")

    agent = _agent(_UpdatesThenOverflow(), stream_model_events=True)
    recover = AsyncMock(return_value=False)
    agent.context_engine.recover_from_model_exception = recover

    with pytest.raises(Exception):
        await agent.invoke(_inputs("long"), _streaming=True)

    # Nothing was shown, so the context engine may still compress and ask again.
    assert recover.await_args.kwargs["stream_chunks_emitted"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("stream_model_events", [True, False], ids=["asked", "not_asked"])
async def test_a_rail_stops_the_answer_while_a_tool_call_is_written(stream_model_events):
    reply = _message("Let me check.", closed=False) + _CALL_STARTED + [{"type": "response.completed", "response": {}}]
    model, bodies = _scripted_model([(reply, None)])

    def stop_at_tool_call(ctx, chunk):
        if chunk.tool_calls:
            ctx.request_model_stream_stop("enough")

    rail = _InspectorRail(stop_at_tool_call)
    agent = _agent(model, stream_model_events=stream_model_events)
    await agent.register_rail(rail)
    frames = await _frames(agent, _inputs("weather?"))

    final = _final(frames)
    assert final["output"] == "Let me check."
    assert final["termination_reason"] == AgentTerminationReason.STREAM_STOPPED
    assert len(bodies) == 1
    # The half-written call was neither run nor stored; the text shown so far was.
    [stored] = [message for message in rail.messages if message.role == "assistant"]
    assert (stored.content, stored.tool_calls or []) == ("Let me check.", [])
    assert [frame.type for frame in frames].count("tool_call") == 0
    if stream_model_events:
        closing = _updates(frames)[-1]
        assert closing["kind"] == "stream_interrupted"
        assert (closing["reason"], closing["message"]) == ("stream_stopped", "enough")
        assert closing["open_item_ids"] == ["fc_1"]


@pytest.mark.asyncio
async def test_retry_after_usage_failure_drops_the_stopped_answer(monkeypatch):
    model, bodies = _scripted_model([(_message("Partial"), None), (_message("Complete."), None)])
    agent = _agent(model)

    def stop_first_attempt(ctx, chunk):
        if ctx.retry_attempt == 0 and chunk.content:
            ctx.request_model_stream_stop("enough")

    await agent.register_rail(_InspectorRail(stop_first_attempt))
    await agent.register_rail(_RetryOnceRail())
    monkeypatch.setattr(agent, "_emit_context_usage", AsyncMock(side_effect=[RuntimeError("usage failed"), None]))

    frames = await _frames(agent, _inputs("weather?"))

    assert len(bodies) == 2
    assert _final(frames)["termination_reason"] == AgentTerminationReason.TEXT_TERMINATION
    assert _final(frames)["output"] == "Complete."
    kinds = [frame.type for frame in frames]
    assert kinds.count("llm_stream_restart") == 1
    restart = kinds.index("llm_stream_restart")
    assert _texts(frames[:restart]) == ["Partial"]
    assert _texts(frames[restart:]) == ["Complete."]


@pytest.mark.asyncio
async def test_a_stop_asked_for_before_the_answer_streams_is_dropped():
    model, bodies = _scripted_model([(_message("Sunny."), None)])

    class _EarlyStopRail(AgentRail):
        async def before_model_call(self, ctx):
            ctx.request_model_stream_stop("too early")

    agent = _agent(model)
    await agent.register_rail(_EarlyStopRail())
    result = await agent.invoke(_inputs("weather?"), _streaming=True)

    assert result["output"] == "Sunny."
    assert result["termination_reason"] == AgentTerminationReason.TEXT_TERMINATION


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt_stream_on_steer", [True, False], ids=["interrupts", "waits"])
async def test_a_waiting_instruction_stops_the_answer_only_when_asked(interrupt_stream_on_steer):
    model, bodies = _scripted_model([(_message("Sunny", " in Paris."), None), (_message("Noted."), None)])

    def user_types_meanwhile(ctx, chunk):
        if chunk.content == "Sunny":
            ctx.push_steering("answer in French")

    agent = _agent(model, interrupt_stream_on_steer=interrupt_stream_on_steer)
    await agent.register_rail(_InspectorRail(user_types_meanwhile))
    result = await agent.invoke(_inputs("weather?", _steering_queue=asyncio.Queue()), _streaming=True)

    assert result["output"] == "Noted."
    assert len(bodies) == 2
    first_answer = "Sunny" if interrupt_stream_on_steer else "Sunny in Paris."
    history = [(item.get("role"), item.get("content")) for item in bodies[1]["input"] if item.get("role")]
    assert ("assistant", first_answer) in [(role, _text_of(content)) for role, content in history]
    assert any("[STEERING] answer in French" in _text_of(content) for role, content in history if role == "user")


class _OneInstructionPerCall(AgentRail):
    """Lets each model call take one waiting instruction, as TeamPolicyRail can for team members."""

    async def before_steering_drain(self, ctx):
        ctx.inputs.limit = 1


@pytest.mark.asyncio
async def test_instructions_held_back_for_later_calls_dont_stop_their_answers():
    model, bodies = _scripted_model([(_message("Answer", " number ", str(n), "."), None) for n in (1, 2, 3)])
    agent = _agent(model, interrupt_stream_on_steer=True)
    await agent.register_rail(_OneInstructionPerCall())
    queue = asyncio.Queue()
    for instruction in ("one", "two", "three"):
        queue.put_nowait(instruction)

    result = await agent.invoke(_inputs("start", _steering_queue=queue), _streaming=True)

    assert result["output"] == "Answer number 3."
    answers = [_text_of(item.get("content")) for item in bodies[-1]["input"] if item.get("role") == "assistant"]
    assert answers == ["Answer number 1.", "Answer number 2."]


class _InstructionArrivesBeforeTheAnswer(AgentRail):
    """Queues one instruction after the steering drain, before the first answer streams: in a rail
    that runs before the model call (as context compression does), or while a broken answer waits for its retry.
    """

    def __init__(self, arrives_in: str):
        super().__init__()
        self._arrives_in = arrives_in
        self._sent = False

    def _arrive(self, ctx, hook: str) -> None:
        if hook == self._arrives_in and not self._sent:
            self._sent = True
            ctx.push_steering("answer in French")

    async def before_model_call(self, ctx):
        self._arrive(ctx, "before_model_call")

    async def on_model_exception(self, ctx):
        if ctx.retry_attempt == 0:
            ctx.request_retry()
        self._arrive(ctx, "before_retry")


@pytest.mark.asyncio
@pytest.mark.parametrize("arrives_in", ["before_model_call", "before_retry"])
async def test_an_instruction_that_arrives_before_the_answer_streams_stops_it(arrives_in):
    replies = [(_message("Sunny", " in Paris."), None), (_message("Noted."), None)]
    if arrives_in == "before_retry":
        # The first reply drops after "Sunny" was shown; the retried request gets the whole answer.
        replies.insert(0, (_message("Sunny", " in Paris."), StreamFault.cut(after=3)))
    model, bodies = _scripted_model(replies)
    agent = _agent(model, interrupt_stream_on_steer=True)
    await agent.register_rail(_InstructionArrivesBeforeTheAnswer(arrives_in))

    result = await agent.invoke(_inputs("weather?", _steering_queue=asyncio.Queue()), _streaming=True)

    assert result["output"] == "Noted."
    assert len(bodies) == len(replies)
    history = [(item.get("role"), _text_of(item.get("content"))) for item in bodies[-1]["input"] if item.get("role")]
    assert ("assistant", "Sunny") in history
    assert any("[STEERING] answer in French" in content for role, content in history if role == "user")


@pytest.mark.asyncio
async def test_each_model_call_numbers_its_retries_from_one_context_recovery_included():
    class _SecondCallOverflowsOnce:
        def __init__(self):
            self.calls = 0

        async def stream(self, **kwargs):
            self.calls += 1
            if self.calls == 2:
                started = ModelStreamEvent(kind=ModelStreamEventKind.RESPONSE_STARTED)
                yield AssistantMessageChunk(stream_events=(started,))
                raise build_error(StatusCode.MODEL_CALL_FAILED, error_msg="maximum context length exceeded")
            yield AssistantMessageChunk(content=f"Answer {self.calls}.", usage_metadata=_USAGE)

    # One instruction per model call: a first answer, then a call that overflows and is recovered.
    agent = _agent(_SecondCallOverflowsOnce(), stream_model_events=True)
    await agent.register_rail(_OneInstructionPerCall())
    agent.context_engine.recover_from_model_exception = AsyncMock(return_value=True)
    queue = asyncio.Queue()
    for instruction in ("one", "two"):
        queue.put_nowait(instruction)

    frames = await _frames(agent, _inputs("start", _steering_queue=queue))

    restarts = [frame.payload for frame in frames if frame.type == "llm_stream_restart"]
    assert restarts == [{"reason": "model_error", "retry": 1, "result_type": "answer"}]
    assert _final(frames)["output"] == "Answer 3."


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "".join(part.get("text", "") for part in content)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream_model_events", [True, False], ids=["asked", "not_asked"])
async def test_every_caller_hears_the_answer_restart_before_a_retry(stream_model_events):
    # The first reply drops after "Sunny" was shown; the retry gives the whole answer.
    model, bodies = _scripted_model(
        [(_message("Sunny", " in Paris."), StreamFault.cut(after=3)), (_message("Sunny", " in Paris."), None)]
    )
    agent = _agent(model, stream_model_events=stream_model_events)
    await agent.register_rail(_RetryOnceRail())
    frames = await _frames(agent, _inputs("weather?"))

    kinds = [frame.type for frame in frames]
    assert kinds.count("llm_stream_restart") == 1
    restart = kinds.index("llm_stream_restart")
    assert frames[restart].payload == {"reason": "connection_lost", "retry": 1, "result_type": "answer"}
    assert _texts(frames[:restart]) == ["Sunny"]
    assert _texts(frames[restart:]) == ["Sunny", " in Paris."]
    assert _final(frames)["output"] == "Sunny in Paris."
    # The partial answer never reached the stored conversation.
    assert [item.get("role") for item in bodies[1]["input"]] == ["user"]
    if stream_model_events:
        before = [update["kind"] for update in _updates(frames[:restart])]
        after = [update["kind"] for update in _updates(frames[restart:])]
        assert before[-1] == "stream_interrupted" and before.count("stream_interrupted") == 1
        assert after[0] == "response_started" and after[-1] == "response_done"


@pytest.mark.asyncio
async def test_no_restart_notice_when_nothing_was_shown():
    model, bodies = _scripted_model([(_message("Sunny."), StreamFault.cut(after=0)), (_message("Sunny."), None)])
    agent = _agent(model, stream_model_events=True)
    await agent.register_rail(_RetryOnceRail())
    frames = await _frames(agent, _inputs("weather?"))

    assert len(bodies) == 2
    assert "llm_stream_restart" not in [frame.type for frame in frames]
    assert _final(frames)["output"] == "Sunny."


@pytest.mark.asyncio
async def test_a_tool_call_shown_alone_gets_the_restart_notice_too():
    # Without updates, a call being written reaches callers only as tool-call deltas. The stream drops after one.
    model, _ = _scripted_model([([_CREATED] + _CALL_STARTED, StreamFault.cut(after=3)), (_message("Sunny."), None)])
    agent = _agent(model)
    await agent.register_rail(_RetryOnceRail())
    frames = await _frames(agent, _inputs("weather?"))

    kinds = [frame.type for frame in frames]
    assert kinds.count("llm_stream_restart") == 1
    restart = kinds.index("llm_stream_restart")
    deltas = [frame.payload["tool_calls"] for frame in frames[:restart] if "tool_calls" in frame.payload]
    assert deltas[-1][0]["arguments"] == '{"city":'
    assert frames[restart].payload == {"reason": "connection_lost", "retry": 1, "result_type": "answer"}
    assert _final(frames)["output"] == "Sunny."


class _ScriptedChunks:
    """A model streaming the same chunks on every request; keeps each request's messages."""

    def __init__(self, *chunks: AssistantMessageChunk):
        self._chunks = chunks
        self.requests = []

    async def stream(self, **kwargs):
        self.requests.append(kwargs["messages"])
        for chunk in self._chunks:
            yield chunk


@pytest.mark.asyncio
async def test_an_update_only_chunk_that_writes_no_frames_does_not_trigger_a_restart():
    class EmptyUpdate(AssistantMessageChunk):
        def carries_only_stream_events(self) -> bool:
            return True

    class InterruptedModel:
        async def stream(self, **kwargs):
            yield EmptyUpdate()
            raise RuntimeError("connection dropped")

    backup = _ScriptedChunks(AssistantMessageChunk(content="Recovered.", usage_metadata=_USAGE))
    agent = _agent(InterruptedModel(), stream_model_events=True)
    await agent.register_rail(ModelBackupRail([backup]))
    frames = await _frames(agent, _inputs("weather?"))

    assert not _updates(frames)
    assert "llm_stream_restart" not in [frame.type for frame in frames]
    assert _texts(frames) == ["Recovered."]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "shown",
    [
        # A reasoning model runs out of output tokens before it answers.
        [
            AssistantMessageChunk(reasoning_content="Light"),
            AssistantMessageChunk(reasoning_content=" scatters", finish_reason="length", usage_metadata=_USAGE),
        ],
        # The provider ends the stream with an error after some text.
        [
            AssistantMessageChunk(content="Sunny"),
            AssistantMessageChunk(content=" in", finish_reason="error", usage_metadata=_USAGE),
        ],
    ],
    ids=["reasoning", "text"],
)
async def test_a_response_rejected_after_its_stream_ended_gets_the_restart_notice_too(shown):
    # The stream ends normally, the response check then fails it, and the backup model is asked.
    first = _ScriptedChunks(*shown)
    backup = _ScriptedChunks(AssistantMessageChunk(content="Sunny in Paris.", usage_metadata=_USAGE))
    agent = _agent(first)
    await agent.register_rail(ModelBackupRail([backup]))
    frames = await _frames(agent, _inputs("weather?"))

    kinds = [frame.type for frame in frames]
    assert kinds.count("llm_stream_restart") == 1
    restart = kinds.index("llm_stream_restart")
    assert frames[restart].payload == {"reason": "model_error", "retry": 1, "result_type": "answer"}
    before = [frame.payload["content"] for frame in frames[:restart] if frame.type in ("llm_reasoning", "llm_output")]
    assert before == [chunk.reasoning_content or chunk.content for chunk in shown]
    assert _texts(frames[restart:]) == ["Sunny in Paris."]
    assert _final(frames)["output"] == "Sunny in Paris."
    # The rejected answer never reached the stored conversation.
    assert [message.role for message in backup.requests[0]] == ["system", "user"]


@pytest.mark.asyncio
async def test_a_stream_timeout_closes_the_updates_it_left_open():
    model, _ = _scripted_model(
        [(_message("Sunny", " in Paris."), StreamFault.stall(after=3, seconds=2.0))], stream_idle_timeout=0.2
    )
    agent = _agent(model, stream_model_events=True)
    frames = []
    await Runner.start()
    try:
        with pytest.raises(BaseError, match="LLM stream timeout"):
            async for frame in agent.stream(_inputs("weather?")):
                frames.append(frame)
    finally:
        await Runner.stop()

    updates = _updates(frames)
    assert [update["kind"] for update in updates] == [
        "response_started", "item_started", "text_delta", "stream_interrupted",
    ]
    assert (updates[-1]["reason"], updates[-1]["open_item_ids"]) == ("timeout", ["msg_1"])
    assert "LLM stream timeout" in updates[-1]["message"]
