# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Legacy agents read the conversation id from inputs, so Runner must fill it in."""

from unittest.mock import Mock

import pytest

from openjiuwen.core.runner import runner as runner_module


class _RecordingLegacyAgent:
    def __init__(self):
        self.seen = []

    async def invoke(self, inputs, session=None):
        self.seen.append(dict(inputs))
        return {"output": "ok"}

    async def stream(self, inputs, session=None):
        self.seen.append(dict(inputs))
        yield {"output": "ok"}


@pytest.fixture(name="legacy_runner")
def legacy_runner_fixture(monkeypatch):
    async def fake_prepare_agent(agent, inputs, session=None):
        return agent, None

    monkeypatch.setattr(runner_module, "LegacyBaseAgent", _RecordingLegacyAgent)
    monkeypatch.setattr(runner_module.GLOBAL_RUNNER, "_prepare_agent", fake_prepare_agent)
    return runner_module.GLOBAL_RUNNER


@pytest.mark.asyncio
async def test_run_agent_forwards_the_session_id(legacy_runner):
    agent = _RecordingLegacyAgent()
    inputs = {"query": "q"}

    await legacy_runner.run_agent(agent, inputs, session="conv-A")

    assert agent.seen[0]["conversation_id"] == "conv-A"
    assert inputs == {"query": "q"}


@pytest.mark.asyncio
async def test_run_agent_forwards_the_id_of_a_session_object(legacy_runner):
    agent = _RecordingLegacyAgent()
    session = Mock(spec=runner_module.AgentSession)
    session.get_session_id.return_value = "conv-D"
    inputs = {"query": "q"}

    await legacy_runner.run_agent(agent, inputs, session=session)

    assert agent.seen[0]["conversation_id"] == "conv-D"
    assert inputs == {"query": "q"}


@pytest.mark.asyncio
async def test_run_agent_streaming_forwards_the_session_id(legacy_runner):
    agent = _RecordingLegacyAgent()

    [chunk async for chunk in legacy_runner.run_agent_streaming(agent, {"query": "q"}, session="conv-B")]

    assert agent.seen[0]["conversation_id"] == "conv-B"


@pytest.mark.asyncio
async def test_run_agent_keeps_the_conversation_id_from_inputs(legacy_runner):
    agent = _RecordingLegacyAgent()
    inputs = {"query": "q", "conversation_id": "conv-C"}

    await legacy_runner.run_agent(agent, inputs, session="conv-A")

    assert agent.seen[0]["conversation_id"] == "conv-C"
    assert inputs == {"query": "q", "conversation_id": "conv-C"}


@pytest.mark.asyncio
async def test_run_agent_without_a_session_leaves_inputs_alone(legacy_runner):
    agent = _RecordingLegacyAgent()
    inputs = {"query": "q"}

    await legacy_runner.run_agent(agent, inputs)

    assert "conversation_id" not in agent.seen[0]
    assert inputs == {"query": "q"}
