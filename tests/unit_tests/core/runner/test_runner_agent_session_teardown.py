"""run_agent / run_agent_streaming 在智能体执行失败时仍要收尾会话。

回归用例对应 .agents/agent-docs/bugfix/runner/B_20261231_1102_agent-session-teardown-on-run-failure.md。
"""

import pytest

from openjiuwen.core.runner.runner import GLOBAL_RUNNER, Runner


class BoomAgent:
    """调用即失败的智能体，用来验证异常路径上的会话收尾。"""

    async def invoke(self, inputs, session=None):
        raise RuntimeError("boom")

    async def stream(self, inputs, session=None, **kwargs):
        raise RuntimeError("boom")
        yield


class ChunkAgent:
    """连续产出若干片，用来验证消费方提前关闭时的收尾。"""

    async def stream(self, inputs, session=None, **kwargs):
        for index in range(3):
            yield {"chunk": index}


class RecordingSession:
    def __init__(self, post_run_error=None):
        self.pre_run_calls = 0
        self.post_run_calls = 0
        self._post_run_error = post_run_error

    async def pre_run(self, inputs=None):
        self.pre_run_calls += 1

    async def post_run(self):
        self.post_run_calls += 1
        if self._post_run_error is not None:
            raise self._post_run_error


def _install(monkeypatch, agent, session):
    async def fake_prepare(agent_arg, inputs, session_arg=None):
        return agent, session

    monkeypatch.setattr(GLOBAL_RUNNER, "_prepare_agent", fake_prepare)
    return session


@pytest.mark.asyncio
async def test_run_agent_post_runs_when_invoke_raises(monkeypatch):
    session = _install(monkeypatch, BoomAgent(), RecordingSession())

    with pytest.raises(RuntimeError, match="boom"):
        await Runner.run_agent("any", {"query": "hi"})

    assert session.post_run_calls == 1


@pytest.mark.asyncio
async def test_run_agent_post_run_failure_keeps_original_error(monkeypatch):
    session = _install(monkeypatch, BoomAgent(), RecordingSession(post_run_error=OSError("commit failed")))

    with pytest.raises(RuntimeError, match="boom"):
        await Runner.run_agent("any", {"query": "hi"})

    assert session.post_run_calls == 1


@pytest.mark.asyncio
async def test_run_agent_post_runs_after_stream_raises(monkeypatch):
    session = _install(monkeypatch, BoomAgent(), RecordingSession())

    with pytest.raises(RuntimeError, match="boom"):
        async for _ in Runner.run_agent_streaming("any", {"query": "hi"}):
            pass

    assert session.post_run_calls == 1


@pytest.mark.asyncio
async def test_stream_close_runs_post_run_once(monkeypatch):
    session = _install(monkeypatch, ChunkAgent(), RecordingSession())

    stream = Runner.run_agent_streaming("any", {"query": "hi"})
    first = await stream.__anext__()
    assert first == {"chunk": 0}
    await stream.aclose()

    assert session.post_run_calls == 1


@pytest.mark.asyncio
async def test_stream_success_propagates_post_run_failure(monkeypatch):
    session = _install(monkeypatch, ChunkAgent(), RecordingSession(post_run_error=OSError("commit failed")))

    with pytest.raises(OSError, match="commit failed"):
        async for _ in Runner.run_agent_streaming("any", {"query": "hi"}):
            pass

    assert session.post_run_calls == 1


@pytest.mark.asyncio
async def test_stream_error_keeps_original_error(monkeypatch):
    session = _install(monkeypatch, BoomAgent(), RecordingSession(post_run_error=OSError("commit failed")))

    with pytest.raises(RuntimeError, match="boom"):
        async for _ in Runner.run_agent_streaming("any", {"query": "hi"}):
            pass

    assert session.post_run_calls == 1
