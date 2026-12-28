# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""会话 pre_run 只发生在真正使用该会话的分支（C-RN-05 回归用例）。"""

import pytest

import openjiuwen.core.runner.runner as runner_module
from openjiuwen.core.runner.runner import GLOBAL_RUNNER, Runner


class FakeSession:
    def __init__(self, log):
        self.log = log

    async def pre_run(self, inputs=None):
        self.log.append("pre_run")

    async def post_run(self):
        self.log.append("post_run")


class FakeAgent:
    def __init__(self, log):
        self.log = log
        self.received_session = "unset"

    async def invoke(self, inputs, session=None):
        self.log.append("invoke")
        self.received_session = session
        return {"ok": True}

    async def stream(self, inputs, session=None, **kwargs):
        self.log.append("stream")
        self.received_session = session
        yield {"chunk": 0}


class DummyLegacyAgent(FakeAgent):
    pass


@pytest.fixture(autouse=True)
def patch_agent_session(monkeypatch):
    monkeypatch.setattr(runner_module, "AgentSession", FakeSession)


@pytest.mark.asyncio
async def test_remote_agent_does_not_pre_run_caller_session(monkeypatch):
    log = []
    agent = FakeAgent(log)
    monkeypatch.setattr(type(GLOBAL_RUNNER), "_is_remote_agent", staticmethod(lambda _agent: True))

    await Runner.run_agent(agent, {"query": "hi"}, session=FakeSession(log))

    assert log == ["invoke"]
    assert agent.received_session is None


@pytest.mark.asyncio
async def test_legacy_agent_does_not_pre_run_session(monkeypatch):
    log = []
    monkeypatch.setattr(runner_module, "LegacyBaseAgent", DummyLegacyAgent)
    agent = DummyLegacyAgent(log)

    await Runner.run_agent(agent, {"query": "hi"}, session=FakeSession(log))

    assert log == ["invoke"]
    assert agent.received_session is None


@pytest.mark.asyncio
async def test_normal_agent_pre_runs_before_invoke():
    log = []
    session = FakeSession(log)
    agent = FakeAgent(log)

    await Runner.run_agent(agent, {"query": "hi"}, session=session)

    assert log == ["pre_run", "invoke", "post_run"]
    assert agent.received_session is session


@pytest.mark.asyncio
async def test_normal_agent_pre_runs_before_stream():
    log = []
    session = FakeSession(log)
    agent = FakeAgent(log)

    async for _ in Runner.run_agent_streaming(agent, {"query": "hi"}, session=session):
        pass

    assert log == ["pre_run", "stream", "post_run"]
