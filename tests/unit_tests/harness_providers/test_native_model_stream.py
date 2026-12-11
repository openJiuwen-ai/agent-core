# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""The native harness turns a DeepAgent's model stream updates into item events for hosts that ask.

Chunk-level tests feed ``_consume_chunk`` the frames ReActAgent writes (built with its own
frame helpers). End-to-end tests drive ``DeepAgentHarness.start / send / turn_events`` with a
real DeepAgent whose Responses ``Model`` plays scripted SSE replies; the fake servers'
``faulty_stream`` (``tests/unit_tests/fixtures/fake_llm_servers.py``) breaks one on purpose.
"""

from __future__ import annotations

import json
import uuid
from typing import Any, Optional
from unittest.mock import patch

import httpx
import pytest

from openjiuwen.core.foundation.llm import (
    LLMApiMode,
    Model,
    ModelClientConfig,
    ModelRequestConfig,
    ModelStreamEvent,
    ModelStreamEventKind,
)
from openjiuwen.core.foundation.llm.utils.responses_transport import OpenAIAccountResponsesTransport
from openjiuwen.core.runner import Runner
from openjiuwen.core.session.stream.base import OutputSchema
from openjiuwen.core.single_agent import AgentCard
from openjiuwen.core.single_agent.agents._model_stream import stream_event_frame, stream_restart_frame
from openjiuwen.harness.rails.model_anomaly_detection_rail import ModelAnomalyDetectionRail
from openjiuwen.harness_protocol import (
    AbortMode,
    DeliveryMode,
    HarnessContext,
    HarnessInput,
    HostCapability,
    ItemEventKind,
    ItemLifecycleEvent,
    OutputChannel,
    OutputEvent,
    OutputOperation,
    ProviderEvent,
    TurnEventKind,
    TurnLifecycleEvent,
    json_value_to_builtin,
)
from openjiuwen.harness_providers.base import PendingTurn
from openjiuwen.harness_providers.native import STREAM_RESTART_EVENT_TYPE, DeepAgentHarness
from openjiuwen.harness_providers.native.harness import _TurnState, enable_model_stream_events
from openjiuwen.harness_providers.native.model_stream import (
    ARGUMENTS_BATCH_BYTES,
    ARGUMENTS_BATCH_SECONDS,
    ModelStreamItems,
)
from tests.unit_tests.fixtures.deep_agent_interrupts import CountingTool
from tests.unit_tests.fixtures.fake_llm_servers import StreamFault, faulty_stream

_OBSERVED = frozenset({HostCapability.MODEL_STREAM_OBSERVATION})
_MODEL = "gpt-5.6-luna"
_USAGE = {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
Kind = ModelStreamEventKind


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _update(kind: ModelStreamEventKind, **fields: Any) -> OutputSchema:
    """An ``llm_stream_event`` frame exactly as ReActAgent writes it."""
    return stream_event_frame(ModelStreamEvent(kind=kind, **fields), index=0)


def _text(content: str) -> OutputSchema:
    return OutputSchema(type="llm_output", index=0, payload={"content": content, "result_type": "answer"})


def _reasoning(content: str) -> OutputSchema:
    return OutputSchema(type="llm_reasoning", index=0, payload={"content": content, "result_type": "answer"})


def _call(item_id: str = "fc_1", **fields: Any) -> dict:
    return {"item_id": item_id, "item_type": "function_call", "output_index": 0, "call_id": "call_1",
            "name": "get_weather", "tool_call_index": 0, **fields}


def _message(item_id: str = "msg_1") -> dict:
    return {"item_id": item_id, "item_type": "message", "output_index": 0}


def _tool_call(call_id: str) -> OutputSchema:
    """The ``tool_call`` chunk the harness's observation rail writes when a tool starts."""
    return OutputSchema(type="tool_call", index=0, payload={"tool_call_id": call_id, "tool_name": "get_weather"})


async def _consume(frames: list[OutputSchema], *, observed: bool, clock: Optional[_Clock] = None):
    """Feed frames to one turn's ``_consume_chunk``; return the emitted ``(payload, item_id)`` pairs and state."""
    harness = DeepAgentHarness(lambda _context: None)
    emitted: list[tuple[Any, Optional[str]]] = []

    async def _capture(payload: Any, *, turn=None, item_id=None, **_kwargs: Any) -> None:
        emitted.append((payload, item_id))

    harness._emit = _capture
    turn = PendingTurn(content="hi", message_id="m1", turn_id="t1", accepted_mode=DeliveryMode.AUTO)
    state = _TurnState("t1")
    if observed:
        state.model_stream = ModelStreamItems(clock=clock or _Clock())
    for frame in frames:
        await harness._consume_chunk(turn, state, frame)
    return emitted, state, harness, turn


def _items(emitted) -> list[tuple[str, str, Optional[str], dict]]:
    """``(kind, item_type, item_id, data)`` of each item event, data as plain JSON."""
    items = []
    for event, item_id in emitted:
        if isinstance(event, ItemLifecycleEvent):
            items.append((event.kind.value, event.item_type, item_id, json_value_to_builtin(event.data)))
    return items


def _provider_events(emitted, event_type: str) -> list[ProviderEvent]:
    return [event for event, _ in emitted if getattr(event, "event_type", None) == event_type]


def _snapshots(emitted) -> list[OutputEvent]:
    outputs = [event for event, _ in emitted if isinstance(event, OutputEvent)]
    return [event for event in outputs if event.operation is OutputOperation.SNAPSHOT]


def _assert_every_item_closed(item_events) -> None:
    """Each item: one STARTED first, one COMPLETED last, only UPDATED between."""
    by_item: dict[str, list[str]] = {}
    for kind, _type, item_id, _data in item_events:
        by_item.setdefault(item_id, []).append(kind)
    for item_id, kinds in by_item.items():
        assert kinds[0] == "started" and kinds[-1] == "completed", (item_id, kinds)
        assert set(kinds[1:-1]) <= {"updated"}, (item_id, kinds)


# ---------------------------------------------------------------------------
# Chunk level
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.level0
async def test_without_the_capability_updates_reach_no_host():
    frames = [
        _update(Kind.RESPONSE_STARTED, response_id="resp_1"),
        _update(Kind.ITEM_STARTED, **_message()),
        _update(Kind.TEXT_DELTA, **_message(), delta="Hi"),
        _text("Hi"),
        _update(Kind.ITEM_DONE, **_message(), status="completed"),
        _update(Kind.RESPONSE_DONE, response_id="resp_1", status="completed"),
    ]

    emitted, state, _harness, _turn = await _consume(frames, observed=False)

    assert [type(event) for event, _ in emitted] == [OutputEvent]
    assert emitted[0][0].content == "Hi" and emitted[0][0].operation is OutputOperation.DELTA
    assert state.answer_parts == ["Hi"]


@pytest.mark.asyncio
@pytest.mark.level0
async def test_items_open_and_close_with_their_updates_and_text_stays_an_output_delta():
    frames = [
        _update(Kind.RESPONSE_STARTED, response_id="resp_1", model=_MODEL),
        _update(Kind.ITEM_STARTED, item_id="rs_1", item_type="reasoning", output_index=0),
        _update(Kind.ITEM_DONE, item_id="rs_1", item_type="reasoning", output_index=0, status="completed"),
        _update(Kind.ITEM_STARTED, **_message()),
        _update(Kind.TEXT_DELTA, **_message(), delta="Hi"),
        _text("Hi"),
        _update(Kind.ITEM_DONE, **_message(), status="completed"),
        _update(Kind.RESPONSE_DONE, response_id="resp_1", status="completed"),
    ]

    emitted, _state, _harness, _turn = await _consume(frames, observed=True)

    assert _items(emitted) == [
        ("started", "reasoning", "rs_1", {"output_index": 0, "response_id": "resp_1"}),
        ("completed", "reasoning", "rs_1", {"status": "completed"}),
        ("started", "message", "msg_1", {"output_index": 0, "response_id": "resp_1"}),
        ("completed", "message", "msg_1", {"status": "completed"}),
    ]
    outputs = [event for event, _ in emitted if isinstance(event, OutputEvent)]
    assert [(event.content, event.operation) for event in outputs] == [("Hi", OutputOperation.DELTA)]


@pytest.mark.asyncio
@pytest.mark.level1
async def test_small_argument_updates_go_out_as_one_batch_before_the_call_completes():
    frames = [
        _update(Kind.ITEM_STARTED, **_call()),
        _update(Kind.ARGUMENTS_DELTA, **_call(), delta='{"city":'),
        _update(Kind.ARGUMENTS_DELTA, **_call(), delta=' "Paris"}'),
        _update(Kind.ITEM_DONE, **_call(), status="completed"),
    ]

    emitted, _state, _harness, _turn = await _consume(frames, observed=True)

    assert _items(emitted) == [
        ("started", "function_call", "fc_1",
         {"output_index": 0, "call_id": "call_1", "name": "get_weather", "tool_call_index": 0}),
        ("updated", "function_call", "fc_1", {"arguments_delta": '{"city": "Paris"}'}),
        ("completed", "function_call", "fc_1",
         {"status": "completed", "call_id": "call_1", "name": "get_weather", "arguments": '{"city": "Paris"}'}),
    ]


@pytest.mark.asyncio
@pytest.mark.level1
async def test_argument_updates_are_sent_once_a_batch_holds_one_kilobyte():
    piece = "x" * 300
    frames = [_update(Kind.ITEM_STARTED, **_call())]
    frames += [_update(Kind.ARGUMENTS_DELTA, **_call(), delta=piece) for _ in range(7)]
    frames.append(_update(Kind.ITEM_DONE, **_call(), status="completed"))

    emitted, _state, _harness, _turn = await _consume(frames, observed=True)

    batches = [data["arguments_delta"] for kind, _type, _id, data in _items(emitted) if kind == "updated"]
    # 4 x 300 bytes reach the 1 KB limit; the 3 left go out when the call completes.
    assert [len(batch) for batch in batches] == [4 * 300, 3 * 300]
    assert 3 * 300 < ARGUMENTS_BATCH_BYTES <= 4 * 300
    assert _items(emitted)[-1][3]["arguments"] == piece * 7


@pytest.mark.asyncio
@pytest.mark.level1
async def test_argument_updates_older_than_the_time_limit_go_out_with_the_next_update():
    clock = _Clock()
    emitted, state, harness, turn = await _consume([_update(Kind.ITEM_STARTED, **_call())], observed=True, clock=clock)

    await harness._consume_chunk(turn, state, _update(Kind.ARGUMENTS_DELTA, **_call(), delta='{"a"'))
    clock.now = ARGUMENTS_BATCH_SECONDS / 2
    await harness._consume_chunk(turn, state, _update(Kind.ARGUMENTS_DELTA, **_call(), delta=": 1"))
    assert [kind for kind, *_ in _items(emitted)] == ["started"]

    clock.now = ARGUMENTS_BATCH_SECONDS
    await harness._consume_chunk(turn, state, _update(Kind.ARGUMENTS_DELTA, **_call(), delta="}"))
    await harness._consume_chunk(turn, state, _update(Kind.ITEM_DONE, **_call(), status="completed"))

    updates = [data["arguments_delta"] for kind, _type, _id, data in _items(emitted) if kind == "updated"]
    assert updates == ['{"a": 1', "}"]


@pytest.mark.asyncio
@pytest.mark.level0
@pytest.mark.parametrize(
    "closing, status, reason",
    [
        (_update(Kind.STREAM_INTERRUPTED, reason="connection_lost", message="peer closed",
                 open_item_ids=["msg_1", "fc_1"]), "interrupted", "connection_lost"),
        (_update(Kind.STREAM_INTERRUPTED, reason="stream_stopped", message="steering",
                 open_item_ids=["msg_1", "fc_1"]), "interrupted", "stream_stopped"),
        (_update(Kind.STREAM_INTERRUPTED, reason="timeout", open_item_ids=["msg_1", "fc_1"]), "interrupted", "timeout"),
        (_update(Kind.RESPONSE_FAILED, status="failed", message="server error"), "failed", None),
        (_update(Kind.RESPONSE_FAILED, status="cancelled", reason="cancelled"), "cancelled", "cancelled"),
    ],
    ids=["broken", "stopped", "timeout", "failed", "cancelled"],
)
async def test_a_closing_update_completes_every_open_item(closing, status, reason):
    frames = [
        _update(Kind.ITEM_STARTED, **_message()),
        _update(Kind.TEXT_DELTA, **_message(), delta="Let me check."),
        _text("Let me check."),
        _update(Kind.ITEM_DONE, **_message(), status="completed"),
        _update(Kind.ITEM_STARTED, **_message("msg_2")),
        _update(Kind.ITEM_STARTED, **_call(output_index=1)),
        _update(Kind.ARGUMENTS_DELTA, **_call(output_index=1), delta='{"ci'),
        closing,
    ]

    emitted, state, _harness, _turn = await _consume(frames, observed=True)

    items = _items(emitted)
    _assert_every_item_closed(items)
    closed = [(item_id, data) for kind, _type, item_id, data in items[-3:] if kind == "completed"]
    assert [item_id for item_id, _ in closed] == ["msg_2", "fc_1"]
    assert all(data["status"] == status and data.get("reason") == reason for _, data in closed)
    # The arguments written so far go out before the call is closed.
    assert items[-2][:3] == ("updated", "function_call", "fc_1")
    assert closed[1][1]["arguments"] == '{"ci'
    assert state.model_stream.open_item_ids == ()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_a_restart_closes_what_is_left_open_and_restates_each_changed_block_with_the_capability_on():
    frames = [
        _text("Earlier reply."),
        OutputSchema(type="todo.updated", index=0, payload={}),
        _update(Kind.RESPONSE_STARTED, response_id="resp_2"),
        _reasoning("Checking."),
        _update(Kind.ITEM_STARTED, **_message()),
        _update(Kind.TEXT_DELTA, **_message(), delta="Sunny"),
        _text("Sunny"),
        # No closing update reached the harness: the restart closes the message itself.
        stream_restart_frame("connection_lost", 1),
        _update(Kind.ITEM_STARTED, **_message()),
        _update(Kind.TEXT_DELTA, **_message(), delta="Sunny."),
        _text("Sunny."),
        _update(Kind.ITEM_DONE, **_message(), status="completed"),
    ]

    emitted, state, _harness, _turn = await _consume(frames, observed=True)

    assert state.answer_parts == ["Earlier reply.", "Sunny."]
    assert state.reasoning_parts == []
    items = _items(emitted)
    _assert_every_item_closed(items)
    assert [(kind, item_id, data.get("status")) for kind, _type, item_id, data in items] == [
        ("started", "msg_1", None),
        ("completed", "msg_1", "interrupted"),
        # The retried answer reuses the provider's id; the envelope id stays unique in the turn.
        ("started", "msg_1#2", None),
        ("completed", "msg_1#2", "completed"),
    ]
    assert items[1][3]["reason"] == "connection_lost"
    assert items[2][3]["provider_item_id"] == "msg_1"
    # Closed item, then each changed block restated with the text kept (reasoning first), then the announcement.
    types = [getattr(event, "event_type", "") for event, _ in emitted]
    restart_at = types.index(STREAM_RESTART_EVENT_TYPE)
    closed = emitted[restart_at - 3][0]
    assert isinstance(closed, ItemLifecycleEvent) and closed.kind is ItemEventKind.COMPLETED
    restated = [event for event, _ in emitted[restart_at - 2:restart_at]]
    assert [(event.operation, event.channel, event.content) for event in restated] == [
        (OutputOperation.SNAPSHOT, OutputChannel.REASONING, ""),
        (OutputOperation.SNAPSHOT, OutputChannel.ANSWER, "Earlier reply."),
    ]


@pytest.mark.asyncio
@pytest.mark.level1
async def test_a_model_item_never_takes_an_id_a_tool_item_of_the_turn_uses():
    # Tool items use the call id. A message item reuses an earlier tool's id, and a provider names
    # a call's item after its own call id, which the call's tool item takes later.
    frames = [
        _tool_call("call_0"),
        _update(Kind.ITEM_STARTED, **_message("call_0")),
        _update(Kind.ITEM_DONE, **_message("call_0"), status="completed"),
        _update(Kind.ITEM_STARTED, **_call("call_1")),
        _update(Kind.ITEM_DONE, **_call("call_1"), status="completed"),
        _tool_call("call_1"),
    ]

    emitted, _state, _harness, _turn = await _consume(frames, observed=True)

    items = _items(emitted)
    assert [(kind, item_type, item_id) for kind, item_type, item_id, _data in items] == [
        ("started", "tool", "call_0"),
        ("started", "message", "call_0#2"),
        ("completed", "message", "call_0#2"),
        ("started", "function_call", "call_1#2"),
        ("completed", "function_call", "call_1#2"),
        ("started", "tool", "call_1"),
    ]
    assert items[1][3]["provider_item_id"] == "call_0" and items[3][3]["provider_item_id"] == "call_1"


@pytest.mark.asyncio
@pytest.mark.level1
async def test_the_turn_end_completes_items_no_closing_update_ended():
    frames = [_update(Kind.ITEM_STARTED, **_call()), _update(Kind.ARGUMENTS_DELTA, **_call(), delta="{")]
    emitted, state, harness, turn = await _consume(frames, observed=True)

    await harness._close_model_items(turn, state, reason="aborted")

    items = _items(emitted)
    _assert_every_item_closed(items)
    assert items[-1][3] == {"status": "interrupted", "reason": "aborted", "call_id": "call_1",
                            "name": "get_weather", "arguments": "{"}


# ---------------------------------------------------------------------------
# End to end: a real DeepAgent on a scripted Responses model
# ---------------------------------------------------------------------------


def _reply(response_id: str, *items: dict) -> list[dict]:
    """The SSE events of one streamed reply holding ``items`` (built by ``_msg`` and ``_fc``)."""
    events: list[dict] = [
        {"type": "response.created", "response": {"id": response_id, "model": _MODEL, "status": "in_progress"}}
    ]
    for index, item in enumerate(items):
        events.append({"type": "response.output_item.added", "output_index": index, "item": item["added"]})
        for delta in item["deltas"]:
            events.append({"type": item["delta_type"], "item_id": item["done"]["id"], "output_index": index,
                           "content_index": 0, "delta": delta})
        events.append({"type": "response.output_item.done", "output_index": index, "item": item["done"]})
    completed = {"id": response_id, "status": "completed", "output": [item["done"] for item in items], "usage": _USAGE}
    events.append({"type": "response.completed", "response": completed})
    return events


def _msg(item_id: str, *deltas: str) -> dict:
    done = {"type": "message", "id": item_id, "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": "".join(deltas), "annotations": []}]}
    return {"added": {**done, "status": "in_progress", "content": []}, "done": done, "deltas": deltas,
            "delta_type": "response.output_text.delta"}


def _fc(item_id: str, call_id: str, name: str, *deltas: str) -> dict:
    done = {"type": "function_call", "id": item_id, "call_id": call_id, "name": name,
            "arguments": "".join(deltas), "status": "completed"}
    return {"added": {**done, "arguments": "", "status": "in_progress"}, "done": done, "deltas": deltas,
            "delta_type": "response.function_call_arguments.delta"}


def _scripted_model(replies: list[tuple[list[dict], Optional[StreamFault]]]) -> tuple[Model, list[dict]]:
    """A Responses ``Model`` answering request N with ``replies[N]`` (the last one after that)."""
    bodies: list[dict] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        events, fault = replies[min(len(bodies), len(replies)) - 1]
        blocks = [f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode() for event in events]
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              content=faulty_stream(blocks, fault))

    model = Model(
        ModelClientConfig(client_provider="OpenAI", api_key="sk-test-key", api_base="https://api.example.test/v1",
                          api_mode=LLMApiMode.Responses, verify_ssl=False),
        ModelRequestConfig(model=_MODEL),
    )
    model._client._make_responses_transport = lambda **_: OpenAIAccountResponsesTransport(
        transport=httpx.MockTransport(handler)
    )
    return model, bodies


async def _run_turn(tmp_path, replies, capabilities, *, agent_stream_events: bool = False, abort_when=None):
    """One harness turn; returns its events, the inner agent's option and the request bodies.

    ``abort_when(envelope)``, when given, force-aborts the turn at the first event it accepts.
    """
    from openjiuwen.harness.factory import create_deep_agent

    model, bodies = _scripted_model(replies)
    seen: dict[str, Any] = {}

    def factory(_ctx):
        agent = create_deep_agent(
            model=model,
            card=AgentCard(id=f"stream_items_{uuid.uuid4().hex[:8]}", name="StreamItems"),
            workspace=str(tmp_path),
            tools=[CountingTool("get_weather")],
            rails=[ModelAnomalyDetectionRail(backoff_seconds=[0.0])],
            enable_task_loop=False,
            max_iterations=5,
            system_prompt="Follow the scripted model.",
        )
        if agent_stream_events:
            enable_model_stream_events(agent)
        seen["agent"] = agent
        return agent

    harness = DeepAgentHarness(factory)
    context = HarnessContext(agent_name="native", agent_id="native_agent",
                             host_session_id=f"native-{uuid.uuid4().hex[:6]}", system_prompt="",
                             host_capabilities=frozenset(capabilities))
    await Runner.start()
    try:
        with patch("openjiuwen.harness.deep_agent.schedule_image_support_probe", lambda *a, **k: None):
            await harness.start(context)
            try:
                seen["option"] = seen["agent"].react_agent.config.stream_model_events
                seen["steer_stops"] = seen["agent"].react_agent.config.interrupt_stream_on_steer
                receipt = await harness.send(HarnessInput(content="Weather in Paris?"))
                events = []
                async for event in harness.turn_events(receipt.turn_id):
                    events.append(event)
                    if abort_when is not None and abort_when(event):
                        abort_when = None
                        await harness.abort(mode=AbortMode.FORCE)
            finally:
                await harness.stop()
    finally:
        await Runner.stop()
    assert isinstance(events[-1].event, TurnLifecycleEvent)
    # Observing the stream never decides whether a steer stops an answer.
    assert seen["steer_stops"] is False
    return events, seen["option"], bodies


def _e2e_items(events) -> list[tuple[str, str, Optional[str], dict]]:
    return _items(_pairs(events))


def _pairs(events) -> list[tuple[Any, Optional[str]]]:
    """``(payload, item_id)`` of each envelope, as ``_consume`` gives them."""
    return [(envelope.event, envelope.item_id) for envelope in events]


def _texts(result) -> list[str]:
    texts = []
    for message in result.messages:
        texts.extend(block.content for block in message.content if block.kind == "text")
    return texts


def _shape(events) -> list[tuple]:
    """What a host sees of a turn, without ids, times and the turn's own numbers."""
    shape = []
    for envelope in events:
        event = envelope.event
        if isinstance(event, OutputEvent):
            shape.append(("output", event.channel.value, event.operation.value, event.content))
        elif isinstance(event, ItemLifecycleEvent):
            shape.append(("item", event.kind.value, event.item_type))
        elif isinstance(event, ProviderEvent):
            shape.append(("provider", event.event_type))
        elif isinstance(event, TurnLifecycleEvent):
            shape.append(("turn", event.kind.value, event.result.final_output if event.result else None))
        else:
            shape.append((type(event).__name__,))
    return shape


_TOOL_THEN_ANSWER = [
    (_reply("resp_1", _fc("fc_1", "call_1", "get_weather", '{"x":', ' "Paris"}')), None),
    (_reply("resp_2", _msg("msg_2", "Sunny", " in Paris.")), None),
]


@pytest.mark.asyncio
@pytest.mark.level1
async def test_a_host_that_asks_gets_closed_items_for_a_tool_call_and_an_answer(tmp_path):
    events, option, bodies = await _run_turn(tmp_path, _TOOL_THEN_ANSWER, _OBSERVED)

    assert option is True
    assert len(bodies) == 2
    items = _e2e_items(events)
    _assert_every_item_closed(items)
    model_items = [(kind, item_type, item_id) for kind, item_type, item_id, _ in items if item_type != "tool"]
    assert model_items == [
        ("started", "function_call", "fc_1"),
        ("updated", "function_call", "fc_1"),
        ("completed", "function_call", "fc_1"),
        ("started", "message", "msg_2"),
        ("completed", "message", "msg_2"),
    ]
    call_done = [data for kind, item_type, _, data in items if (kind, item_type) == ("completed", "function_call")]
    assert call_done[0]["arguments"] == '{"x": "Paris"}' and call_done[0]["call_id"] == "call_1"
    # The model's call item closes before the tool item opens.
    order = [(kind, item_type) for kind, item_type, _, _ in items]
    assert order.index(("completed", "function_call")) < order.index(("started", "tool"))
    assert events[-1].event.result.final_output == "Sunny in Paris."
    assert _provider_events(_pairs(events), "llm_stream_event") == []


@pytest.mark.asyncio
@pytest.mark.level1
async def test_a_host_that_does_not_ask_sees_the_events_it_saw_before(tmp_path):
    events, option, _bodies = await _run_turn(tmp_path, _TOOL_THEN_ANSWER, frozenset())
    # An agent that streams updates on its own: still nothing of them reaches this host.
    events_on, option_on, _ = await _run_turn(tmp_path, _TOOL_THEN_ANSWER, frozenset(), agent_stream_events=True)

    assert option is False and option_on is True
    assert {item_type for _, item_type, _, _ in _e2e_items(events)} == {"tool"}
    assert _shape(events_on) == _shape(events)
    assert _provider_events(_pairs(events), "llm_stream_event") == []
    assert _provider_events(_pairs(events), STREAM_RESTART_EVENT_TYPE) == []


_BROKEN_THEN_WHOLE = [
    (_reply("resp_1", _msg("msg_1", "Sunny", " in Paris.")), StreamFault.cut(after=3)),
    (_reply("resp_2", _msg("msg_1", "Sunny", " in Paris.")), None),
]


@pytest.mark.asyncio
@pytest.mark.level1
@pytest.mark.parametrize("observed", [True, False], ids=["observed", "not_observed"])
async def test_a_broken_answer_is_restarted_without_its_partial_text(tmp_path, observed):
    capabilities = _OBSERVED if observed else frozenset()
    events, _option, bodies = await _run_turn(tmp_path, _BROKEN_THEN_WHOLE, capabilities)

    assert len(bodies) == 2
    result = events[-1].event.result
    assert result.final_output == "Sunny in Paris."
    assert _texts(result) == ["Sunny in Paris."]
    restarts = _provider_events(_pairs(events), STREAM_RESTART_EVENT_TYPE)
    assert [json_value_to_builtin(event.payload) for event in restarts] == [
        {"reason": "connection_lost", "retry": 1, "result_type": "answer"}
    ]
    snapshots = _snapshots(_pairs(events))
    items = _e2e_items(events)
    if not observed:
        # Guard: a host that did not ask sees the restart as before, with no snapshot or item.
        assert snapshots == [] and items == []
        return
    assert [event.content for event in snapshots] == [""]
    _assert_every_item_closed(items)
    assert [(kind, item_id, data.get("status"), data.get("reason")) for kind, _type, item_id, data in items] == [
        ("started", "msg_1", None, None),
        ("completed", "msg_1", "interrupted", "connection_lost"),
        ("started", "msg_1#2", None, None),
        ("completed", "msg_1#2", "completed", None),
    ]


@pytest.mark.asyncio
@pytest.mark.level1
async def test_an_aborted_turn_closes_the_items_its_stream_left_open(tmp_path):
    # The stream stalls after the call's first argument piece; the host aborts once the call has started.
    stalled = _reply("resp_1", _fc("fc_1", "call_1", "get_weather", '{"x":', ' "Paris"}'))

    def call_started(envelope) -> bool:
        return isinstance(envelope.event, ItemLifecycleEvent) and envelope.event.item_type == "function_call"

    events, _option, _bodies = await _run_turn(
        tmp_path, [(stalled, StreamFault.stall(after=3, seconds=30))], _OBSERVED, abort_when=call_started
    )

    assert events[-1].event.kind is TurnEventKind.ABORTED
    items = _e2e_items(events)
    _assert_every_item_closed(items)
    assert items[-1] == ("completed", "function_call", "fc_1", {
        "status": "interrupted", "reason": "aborted", "call_id": "call_1", "name": "get_weather", "arguments": '{"x":',
    })
