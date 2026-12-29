# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""The CLI drops a model answer that restarts and shows one line for the restart.

The frames come from a real ``ReActAgent`` run whose model stream breaks after part of
an answer and is asked again, with a usage report between the partial answer and the restart.
"""

from __future__ import annotations

import io
import json
from types import SimpleNamespace

import pytest
from rich.console import Console

from openjiuwen.core.foundation.tool import LocalFunction, ToolCard
from openjiuwen.core.runner import Runner
from openjiuwen.harness.cli.ui.renderer import render_stream
from openjiuwen.harness.cli.ui.runner import _output_json
from tests.unit_tests.agent.react_agent.test_react_agent_stream_updates import (
    _CALL_STARTED,
    _CREATED,
    _USAGE,
    _RetryOnceRail,
    _agent,
    _frames,
    _inputs,
    _message,
    _scripted_model,
)
from tests.unit_tests.fixtures.fake_llm_servers import StreamFault

_CALL = {
    "type": "function_call",
    "id": "fc_1",
    "call_id": "call_1",
    "name": "get_weather",
    "arguments": '{"city": "Paris"}',
    "status": "completed",
}


def _says_it_checks_then_calls_the_tool() -> list[dict]:
    events = _message("Let me check. ", closed=False)
    message = events[-1]["item"]
    events.append({"type": "response.output_item.added", "output_index": 1, "item": {**_CALL, "arguments": ""}})
    events.append(
        {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "output_index": 1, "delta": '{"city":'}
    )
    events.append({"type": "response.output_item.done", "output_index": 1, "item": _CALL})
    completed = {"id": "resp_1", "status": "completed", "output": [message, _CALL], "usage": _USAGE}
    events.append({"type": "response.completed", "response": completed})
    return events


async def _replay(frames: list):
    for frame in frames:
        yield frame


def _with_usage_before_restart(frames: list) -> list:
    """Put the run's usage report between the partial answer and the restart.

    The agent writes one there when the failed call reported its input tokens. These scripted
    calls don't, so the retry's report stands in for it.
    """
    types = [frame.type for frame in frames]
    restart = types.index("llm_stream_restart")
    usage = frames[types.index("context.usage", restart)]
    return frames[:restart] + [usage] + frames[restart:]


async def _broken_then_retried_frames(fault: StreamFault, stream_model_events: bool) -> list:
    """A real agent run: the first answer breaks with ``fault``, the retry streams it whole."""
    model, _ = _scripted_model([(_message("Sunny", " in Paris."), fault), (_message("Sunny", " in Paris."), None)])
    agent = _agent(model, stream_model_events=stream_model_events)
    await agent.register_rail(_RetryOnceRail())
    return _with_usage_before_restart(await _frames(agent, _inputs("weather?")))


@pytest.mark.asyncio
@pytest.mark.parametrize("stream_model_events", [True, False], ids=["updates", "no_updates"])
@pytest.mark.parametrize(
    ("fault", "line"),
    [
        (StreamFault.cut(after=3), "connection lost, retrying"),
        (StreamFault.no_closing_event(), "answer interrupted, retrying"),
    ],
    ids=["connection_lost", "missing_closing_event"],
)
async def test_a_restart_drops_the_partial_answer_and_shows_one_line(fault, line, stream_model_events):
    frames = await _broken_then_retried_frames(fault, stream_model_events)
    console = Console(file=io.StringIO(), width=120)

    result = await render_stream(_replay(frames), console)

    assert "llm_stream_restart" in [frame.type for frame in frames]
    assert result.text == "Sunny in Paris."
    assert console.file.getvalue().count(line) == 1


@pytest.mark.asyncio
async def test_json_output_drops_the_partial_answer(capsys):
    frames = await _broken_then_retried_frames(StreamFault.cut(after=3), stream_model_events=False)
    capsys.readouterr()

    await _output_json(_replay(frames), SimpleNamespace(model="gpt-5.6-luna"))

    assert json.loads(capsys.readouterr().out)["result"] == "Sunny in Paris."


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "partial, tool_only",
    [
        pytest.param(_message("Sunny", " in Paris."), False, id="text"),
        pytest.param([_CREATED] + _CALL_STARTED, True, id="tool_only"),
    ],
)
async def test_a_restart_keeps_the_answers_before_it(partial, tool_only):
    model, _ = _scripted_model(
        [
            (_says_it_checks_then_calls_the_tool(), None),
            (partial, StreamFault.cut(after=3)),
            (_message("Sunny", " in Paris."), None),
        ]
    )
    agent = _agent(model)
    await agent.register_rail(_RetryOnceRail())
    asked_for: list[str] = []

    def get_weather(city: str) -> str:
        asked_for.append(city)
        return f"Sunny in {city}."

    card = ToolCard(
        id="cli_restart_get_weather",
        name="get_weather",
        description="Get the weather of a city.",
        input_params={"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
    )
    Runner.resource_mgr.add_tool(LocalFunction(card=card, func=get_weather), tag=agent.card.id)
    agent.ability_manager.add(card)
    try:
        frames = await _frames(agent, _inputs("weather?"))
    finally:
        Runner.resource_mgr.remove_tool(card.id)

    result = await render_stream(_replay(frames), Console(file=io.StringIO(), width=120))

    kinds = [frame.type for frame in frames]
    assert kinds.count("llm_stream_restart") == 1
    if tool_only:
        # Exclude the completed call's own tool deltas before checking the interrupted attempt.
        start = kinds.index("context.usage") + 1
        restart = kinds.index("llm_stream_restart")
        outputs = [frame.payload for frame in frames[start:restart] if frame.type == "llm_output"]
        assert outputs
        assert all(payload.get("tool_calls") and not payload.get("content") for payload in outputs)

    assert asked_for == ["Paris"]
    assert result.text == "Let me check. Sunny in Paris."
