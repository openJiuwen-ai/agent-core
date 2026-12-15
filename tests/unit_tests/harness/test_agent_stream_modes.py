# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise public stream subscriptions with the native session writers."""

from types import SimpleNamespace

import pytest

from openjiuwen.core.events.builtins.event_types.turn import (
    TURN_COMPLETE,
    TURN_START,
    TurnCompleteOutput,
    TurnStartOutput,
)
from openjiuwen.core.runner import Runner
from openjiuwen.core.session.agent import Session
from openjiuwen.core.session.stream import (
    BaseStreamMode,
    CustomSchema,
    OutputSchema,
    StreamEmitter,
    StreamWriterManager,
    TraceSchema,
)
from openjiuwen.core.single_agent.agents.react_agent import ReActAgent
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.harness import DeepAgent, DeepAgentConfig


@pytest.fixture
def stream_source(monkeypatch):
    card = AgentCard(name="stream-selection")
    writers = StreamWriterManager(StreamEmitter())
    session = Session(card=card, stream_writer_manager=writers)
    react = ReActAgent(card)

    async def produce(inputs, active_session, **kwargs):
        assert active_session is session
        # The application-level type is intentionally the same across writers.
        await session.write_stream({"type": "progress", "index": 0, "payload": "first"})
        await writers.get_trace_writer().write({"type": "progress", "payload": "second"})
        await session.write_custom_stream({"type": "progress", "payload": "third"})
        return {"output": "fixture answer", "result_type": "answer"}

    monkeypatch.setattr(react, "invoke", produce)

    def make_agent(path):
        if path == "react":
            return react
        deep = DeepAgent(card).configure(DeepAgentConfig(enable_task_loop=path == "task-loop"))
        deep.set_react_agent(react, initialized=True)

        async def rounds(ctx, active_session):
            yield await produce(ctx.inputs, active_session)

        monkeypatch.setattr(deep, "_run_task_loop", rounds)
        return deep

    return session, writers, make_agent


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["react", "single-round", "task-loop", "runner-single-round"])
@pytest.mark.parametrize(
    ("modes", "expected"),
    [
        pytest.param(None, [OutputSchema, TraceSchema, CustomSchema, OutputSchema], id="default"),
        pytest.param([BaseStreamMode.OUTPUT], [OutputSchema, OutputSchema], id="output"),
        pytest.param([BaseStreamMode.TRACE], [TraceSchema], id="trace"),
        pytest.param([BaseStreamMode.CUSTOM], [CustomSchema], id="custom"),
        pytest.param([BaseStreamMode.CUSTOM, BaseStreamMode.OUTPUT],
                     [OutputSchema, CustomSchema, OutputSchema], id="custom-output"),
        pytest.param([], [], id="empty"),
    ],
)
async def test_public_stream_modes(path, modes, expected, stream_source, monkeypatch):
    session, _, make_agent = stream_source
    agent = make_agent(path)
    completed = []

    async def on_turn(event, active_session):
        assert active_session is session
        if event.event_type == TURN_START:
            return TurnStartOutput(turn_id=event.event_input.turn_id)
        assert event.event_type == TURN_COMPLETE
        completed.append(event.event_input.answer)
        return TurnCompleteOutput(text="finalized answer")

    monkeypatch.setattr(Runner, "get_extension_bus", classmethod(lambda cls: SimpleNamespace(trigger=on_turn)))
    inputs = {"query": "sample"}
    if path == "runner-single-round":
        stream = Runner.run_agent_streaming(agent, inputs, session=session, stream_modes=modes)
    else:
        stream = agent.stream(inputs, session=session, stream_modes=modes)

    chunks = [chunk async for chunk in stream]

    assert [type(chunk) for chunk in chunks] == expected
    if path != "react":
        assert completed == ["fixture answer"]
        if OutputSchema in expected:
            assert chunks[-1].type == "answer"
            assert chunks[-1].payload["output"] == "finalized answer"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["single-round", "task-loop"])
async def test_non_output_answer_labels_survive_turn_finalization(path, stream_source):
    session, writers, make_agent = stream_source
    agent = make_agent(path)
    await writers.get_trace_writer().write({"type": "answer", "payload": {"output": "trace fixture"}})
    await session.write_custom_stream({"type": "answer", "payload": {"output": "custom fixture"}})

    chunks = [chunk async for chunk in agent.stream({"query": "sample"}, session=session)]

    answers = [(type(chunk), chunk.payload["output"]) for chunk in chunks if chunk.type == "answer"]
    assert answers == [
        (TraceSchema, "trace fixture"),
        (CustomSchema, "custom fixture"),
        (OutputSchema, "fixture answer"),
    ]


@pytest.mark.asyncio
async def test_runner_accepts_custom_agent_with_short_stream_signature():
    class ShortSignatureAgent(ReActAgent):
        async def stream(self, inputs, session=None):
            yield (inputs["query"], session.get_session_id())

    agent = ShortSignatureAgent(AgentCard(name="short-stream"))
    session = Session(card=agent.card)
    chunks = [
        chunk async for chunk in Runner.run_agent_streaming(
            agent, {"query": "sample"}, session=session, stream_modes=[BaseStreamMode.OUTPUT],
        )
    ]
    assert chunks == [("sample", session.get_session_id())]
