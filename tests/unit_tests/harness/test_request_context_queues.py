# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Request isolation across the interaction supervisor and task scheduler."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import anyio
import pytest
from opentelemetry.trace import SpanContext

from openjiuwen.core.controller.schema.event import TaskCompletionEvent
from openjiuwen.core.runner import Runner
from openjiuwen.core.session.agent import create_agent_session
from openjiuwen.core.single_agent.rail.base import AgentCallbackEvent
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.extensions.observability.request_context import RequestSnapshot, current_request, use_request
from openjiuwen.harness.deep_agent import DeepAgent
from openjiuwen.harness.schema.config import DeepAgentConfig
from openjiuwen.harness.schema.interaction import SendInputRequest
from openjiuwen.harness.task_loop.task_loop_event_handler import TaskLoopEventHandler
from tests.unit_tests.agent_teams.harness.fixtures import FakeReactAgent


def _request(span_id: int) -> RequestSnapshot:
    # Even the trace and session are identical. Only the request root differs.
    root = SpanContext(trace_id=15, span_id=span_id, is_remote=False)
    return RequestSnapshot(root, f"private-request-{span_id}", "default", "agent.fast")


@pytest.mark.asyncio
async def test_resident_workers_use_the_enqueued_request_for_each_round() -> None:
    agent = DeepAgent(AgentCard(name="request-isolation", description="test"))
    agent.configure(DeepAgentConfig(enable_task_loop=True))
    fake = FakeReactAgent(agent.card)
    agent.set_react_agent(fake, initialized=True)
    events = (
        AgentCallbackEvent.BEFORE_INVOKE,
        AgentCallbackEvent.BEFORE_TASK_ITERATION,
        AgentCallbackEvent.AFTER_TASK_ITERATION,
        AgentCallbackEvent.AFTER_INVOKE,
    )
    observed = []

    async def observe(ctx):
        observed.append((ctx.event, current_request()))

    await Runner.start()
    try:
        for event in events:
            await agent.register_callback(event, observe)
        # Both resident workers inherit a different request at startup.
        with use_request(_request(1)):
            await agent.start()
        stream = await agent.attach_output()
        assert stream is not None
        requests = [_request(2), _request(3), None]
        for query, snapshot in zip(("a", "b", "untraced"), requests):
            with use_request(snapshot):
                await agent.send_input(SendInputRequest(request_id=query, inputs={"query": query}))
        with anyio.fail_after(10):
            async for _ in stream:
                pass

        assert [data["query"] for data in fake.invocations] == ["a", "b", "untraced"]
        assert observed == [(event, snapshot) for snapshot in requests for event in events]
        tasks = await agent.loop_controller.task_manager.get_task()
        assert tasks
        for task in tasks:
            assert "private-request-" not in task.model_dump_json(include={"metadata", "inputs"})
    finally:
        await agent.stop()
        await Runner.stop()


@pytest.mark.asyncio
async def test_superseded_round_cannot_read_or_clear_the_next_request() -> None:
    handler = TaskLoopEventHandler(DeepAgent(AgentCard(name="cancel", description="test")))
    first, second = _request(1), _request(2)
    with use_request(first):
        old_id = handler.prepare_round()
    waiter = asyncio.create_task(handler.wait_completion())
    await asyncio.sleep(0)
    with use_request(second):
        new_id = handler.prepare_round()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert handler.request_for_round(old_id) is None
    assert handler.request_for_round(None) is None
    assert handler.request_for_round(new_id) is second
    handler._resolve_future({"output": "done"}, new_id)
    await handler.wait_completion()
    assert handler.request_for_round(new_id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_direct_task_loop_captures_request_without_input_request_id(stream: bool) -> None:
    agent = DeepAgent(AgentCard(name="direct-request", description="test"))
    agent.configure(DeepAgentConfig(enable_task_loop=True))
    agent.set_react_agent(FakeReactAgent(agent.card), initialized=True)
    observed = []
    snapshot = _request(2)
    await Runner.start()
    session = create_agent_session(session_id="default", card=agent.card)
    try:
        await session.pre_run(inputs={})
        await agent.register_callback(
            AgentCallbackEvent.BEFORE_TASK_ITERATION, lambda ctx: observed.append(current_request())
        )
        with use_request(_request(1)):
            await agent.prepare_interaction_task_loop(session)
        with use_request(snapshot), anyio.fail_after(10):
            if stream:
                async for _ in agent.stream("hello", session=session):
                    pass
            else:
                await agent.invoke("hello", session=session)
        assert observed == [snapshot]
    finally:
        await session.post_run()
        await agent.stop()
        await Runner.stop()


@pytest.mark.asyncio
async def test_internal_auto_invoke_does_not_inherit_the_workers_request(monkeypatch) -> None:
    agent = DeepAgent(AgentCard(name="spawn", description="test"))
    handler = TaskLoopEventHandler(agent)
    observed = asyncio.get_running_loop().create_future()

    async def observe(_query):
        observed.set_result(current_request())

    monkeypatch.setattr(agent, "schedule_auto_invoke_on_spawn_done", observe)
    source = _request(1)
    with use_request(source):
        await handler._complete_session_spawn("task", SimpleNamespace(event=TaskCompletionEvent()), is_error=False)
        assert await asyncio.wait_for(observed, 2) is None
        assert current_request() is source
