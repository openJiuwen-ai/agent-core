import runpy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from openjiuwen.core.common.logging.manager import LogManager
from openjiuwen.core.runner.runner import Runner

DEMO_PATH = Path(__file__).resolve().parents[5] / "examples/intelli_router/intelliRouter_demo.py"


@pytest.mark.asyncio
async def test_demo_streams_with_unified_routing_agent(monkeypatch, capsys):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "offline-test")
    monkeypatch.setattr(LogManager, "initialize", lambda: None)
    demo = runpy.run_path(str(DEMO_PATH))
    monkeypatch.setattr(Runner.resource_mgr, "add_workflow", Mock())
    streamed = []

    async def stream(agent, inputs, *, stream_modes):
        streamed.append(agent)
        yield "hello"

    run_agent = AsyncMock(return_value={"output": SimpleNamespace(result={"response": "hello"})})
    monkeypatch.setattr(Runner, "run_agent_streaming", stream)
    monkeypatch.setattr(Runner, "run_agent", run_agent)

    await demo["async_main"]()

    assert streamed == [run_agent.await_args_list[0].args[0]]
    assert "[chunk #1] hello" in capsys.readouterr().out
