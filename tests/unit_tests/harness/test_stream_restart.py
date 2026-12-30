# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Readers that join a stream's answer text drop an answer that restarts.

The frames come from a real ``ReActAgent`` run whose model stream breaks after part of an
answer and is asked again, with a usage report between the partial answer and the restart.
The ``answer`` frame is left out, so the readers that prefer it fall back to the text they joined.
"""

# pylint: disable=protected-access
from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from openjiuwen.core.runner import Runner
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.harness.deep_agent import DeepAgent
from openjiuwen.harness.schema.config import DeepAgentConfig
from openjiuwen.harness.stream_restart import LLM_STREAM_RESTART, AnswerStart
from openjiuwen.harness.subagent_runtime.stream_output import TurnOutputAggregator
from openjiuwen.harness.tools.subagent.task_tool import _run_subagent_with_observable_stream
from openjiuwen.harness_protocol import DeliveryMode, MessageRole, ProviderEvent
from openjiuwen.harness_providers.base import PendingTurn
from openjiuwen.harness_providers.native import DeepAgentHarness
from openjiuwen.harness_providers.native.harness import _TurnState
from tests.unit_tests.agent.react_agent.test_react_agent_stream_updates import (
    _RetryOnceRail,
    _agent,
    _frames,
    _inputs,
    _message,
    _scripted_model,
)
from tests.unit_tests.cli.test_renderer_stream_restart import _with_usage_before_restart
from tests.unit_tests.fixtures.fake_llm_servers import StreamFault
from tests.unit_tests.harness.test_deep_agent import FakeReactAgent


@pytest.mark.parametrize("boundary", ["tool_call", "tool_result", "answer"])
def test_restart_after_a_boundary_keeps_the_completed_answer(boundary):
    start = AnswerStart()
    text = []
    reasoning = []
    start.see("llm_reasoning", text, reasoning)
    reasoning.append("Check the forecast.")
    start.see("llm_output", text, reasoning)
    text.append("Let me check.")
    start.see(boundary, text, reasoning)

    start.see(LLM_STREAM_RESTART, text, reasoning)

    assert text == ["Let me check."]
    assert reasoning == ["Check the forecast."]


def test_consecutive_restarts_consume_the_answer_offsets_only_once():
    start = AnswerStart()
    text = ["Earlier answer."]
    reasoning = ["Earlier reasoning."]
    start.see("llm_output", text, reasoning)
    text.append("Partial answer.")
    start.see("llm_reasoning", text, reasoning)
    reasoning.append("Partial reasoning.")
    start.see("context.usage", text, reasoning)

    start.see(LLM_STREAM_RESTART, text, reasoning)
    assert text == ["Earlier answer."]
    assert reasoning == ["Earlier reasoning."]

    # A reader may append its own notice before another restart arrives.
    text.append("Retrying.")
    start.see(LLM_STREAM_RESTART, text, reasoning)
    assert text == ["Earlier answer.", "Retrying."]
    assert reasoning == ["Earlier reasoning."]


async def _replay(frames: list):
    for frame in frames:
        yield frame


async def _broken_then_retried_frames() -> list:
    """A real agent run, its answer frame left out: "Sunny" breaks off, the retry streams it whole."""
    model, _ = _scripted_model(
        [(_message("Sunny", " in Paris."), StreamFault.cut(after=3)), (_message("Sunny", " in Paris."), None)]
    )
    agent = _agent(model, stream_model_events=True)
    await agent.register_rail(_RetryOnceRail())
    frames = _with_usage_before_restart(await _frames(agent, _inputs("weather?")))
    return [frame for frame in frames if frame.type != "answer"]


async def _native_harness_text(frames: list) -> str:
    harness = DeepAgentHarness(lambda _context: None)
    emitted: list = []

    async def _capture(payload, **_kwargs) -> None:
        emitted.append(payload)

    harness._emit = _capture
    turn = PendingTurn(content="weather?", message_id="m1", turn_id="t1", accepted_mode=DeliveryMode.AUTO)
    state = _TurnState("t1")
    for frame in frames:
        await harness._consume_chunk(turn, state, frame)
    # The host still hears of the restart.
    assert [event.event_type for event in emitted if isinstance(event, ProviderEvent)].count("llm_stream_restart") == 1
    assistant = state.messages()[0]
    assert assistant.role is MessageRole.ASSISTANT
    return "".join(block.content for block in assistant.content if block.kind == "text")


async def _subagent_output(frames: list) -> str:
    aggregator = TurnOutputAggregator()
    for frame in frames:
        aggregator.consume(frame)
    return aggregator.output()


async def _task_tool_output(frames: list) -> str:
    subagent = SimpleNamespace(stream=lambda inputs, **_: _replay(frames))
    result = await _run_subagent_with_observable_stream(subagent, {"query": "weather?"})
    return result["output"]


class _ReplayingInner(FakeReactAgent):
    def __init__(self, frames: list) -> None:
        super().__init__()
        self.frames = frames

    async def stream(self, inputs, session=None, stream_modes=None):
        for frame in self.frames:
            yield frame


async def _deep_agent_answer(frames: list) -> str:
    agent = DeepAgent(AgentCard(id="restart-test", name="restart-test")).configure(
        DeepAgentConfig(enable_task_loop=False)
    )
    agent.set_react_agent(_ReplayingInner(frames), initialized=False)
    with patch("openjiuwen.harness.deep_agent.schedule_image_support_probe", MagicMock()):
        await Runner.start()
        try:
            inputs = {"query": "weather?", "conversation_id": uuid.uuid4().hex}
            chunks = [chunk async for chunk in agent.stream(inputs)]
        finally:
            await Runner.stop()
    return [chunk.payload for chunk in chunks if chunk.type == "answer"][-1]["output"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "read",
    [_native_harness_text, _subagent_output, _task_tool_output, _deep_agent_answer],
    ids=["native_harness", "subagent_output", "task_tool", "deep_agent"],
)
async def test_a_reader_keeps_only_the_restarted_answer(read):
    frames = await _broken_then_retried_frames()

    assert await read(frames) == "Sunny in Paris."
