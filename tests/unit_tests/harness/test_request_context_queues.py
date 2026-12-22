# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Request isolation across the interaction supervisor and task scheduler."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import anyio
import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.trace import Span

from openjiuwen.core.controller.schema.event import TaskCompletionEvent
from openjiuwen.core.runner import Runner
from openjiuwen.core.session.agent import create_agent_session
from openjiuwen.core.single_agent.rail.base import AgentCallbackEvent
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.extensions.observability.span_context import (
    bind_root_span_context,
    get_bound_root_span,
    get_current_request_id,
    get_root_span,
)
from openjiuwen.extensions.observability.semconv import (
    OJ_AGENT_MODE,
    OJ_REQUEST_ID,
    OJ_SESSION_ID,
)
from openjiuwen.harness.deep_agent import DeepAgent
from openjiuwen.harness.schema.config import DeepAgentConfig
from openjiuwen.harness.schema.interaction import RoundWorkItem, SendInputRequest
from openjiuwen.harness.task_loop.task_loop_event_handler import TaskLoopEventHandler
from tests.unit_tests.agent_teams.harness.fixtures import FakeReactAgent

_TRACER = TracerProvider().get_tracer(__name__)


def _request(span_id: int) -> Span:
    # One live native root per round; the private request id must never reach a task.
    return _TRACER.start_span(
        "agent.fast.default",
        attributes={
            OJ_REQUEST_ID: f"private-request-{span_id}",
            OJ_SESSION_ID: "default",
            OJ_AGENT_MODE: "agent.fast",
        },
    )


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
        child_sid = f"child-{ctx.inputs.query}"
        observed.append((
            ctx.event,
            get_bound_root_span(),
            get_root_span(session_id=child_sid),
            get_current_request_id(),
        ))

    await Runner.start()
    try:
        for event in events:
            await agent.register_callback(event, observe)
        # Both resident workers inherit a different request at startup.
        with bind_root_span_context(_request(1), session_id="worker-child", request_id="worker-request"):
            await agent.start()
        stream = await agent.attach_output()
        assert stream is not None
        rounds = (
            ("a", _request(2), "request-a"),
            ("b", _request(3), "request-b"),
            ("untraced", None, ""),
        )
        for query, root, request_id in rounds:
            child_sid = f"child-{query}" if root is not None else ""
            with bind_root_span_context(root, session_id=child_sid, request_id=request_id):
                await agent.send_input(SendInputRequest(request_id=query, inputs={"query": query}))
        with anyio.fail_after(10):
            async for _ in stream:
                pass

        assert [data["query"] for data in fake.invocations] == ["a", "b", "untraced"]
        assert observed == [
            (event, root, root, request_id)
            for _, root, request_id in rounds
            for event in events
        ]
        tasks = await agent.loop_controller.task_manager.get_task()
        assert tasks
        for task in tasks:
            dumped = task.model_dump_json(include={"metadata", "inputs"})
            assert "private-request-" not in dumped
            for leaked in ("request-a", "request-b", "child-a", "child-b"):
                assert leaked not in dumped
    finally:
        await agent.stop()
        await Runner.stop()


@pytest.mark.asyncio
async def test_superseded_round_cannot_read_or_clear_the_next_request() -> None:
    handler = TaskLoopEventHandler(DeepAgent(AgentCard(name="cancel", description="test")))
    first, second = _request(1), _request(2)
    with bind_root_span_context(first, session_id="session-1", request_id="request-1"):
        old_id = handler.prepare_round()
    waiter = asyncio.create_task(handler.wait_completion())
    await asyncio.sleep(0)
    with bind_root_span_context(second, session_id="session-2", request_id="request-2"):
        new_id = handler.prepare_round()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert handler.request_for_round(old_id) is None
    assert handler.request_for_round(None) is None
    assert handler.request_for_round(new_id) == (second, "session-2", "request-2")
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
    root = _request(2)
    child_sid = "child-direct"
    request_id = "request-direct"
    await Runner.start()
    session = create_agent_session(session_id="default", card=agent.card)
    try:
        await session.pre_run(inputs={})
        await agent.register_callback(
            AgentCallbackEvent.BEFORE_TASK_ITERATION,
            lambda ctx: observed.append((
                get_bound_root_span(),
                get_root_span(session_id=child_sid),
                get_current_request_id(),
            )),
        )
        with bind_root_span_context(_request(1), session_id="worker-child", request_id="worker-request"):
            await agent.prepare_interaction_task_loop(session)
        with bind_root_span_context(root, session_id=child_sid, request_id=request_id), anyio.fail_after(10):
            if stream:
                async for _ in agent.stream("hello", session=session):
                    pass
            else:
                await agent.invoke("hello", session=session)
        assert observed == [(root, root, request_id)]
    finally:
        await session.post_run()
        await agent.stop()
        await Runner.stop()


@pytest.mark.asyncio
async def test_internal_auto_invoke_does_not_inherit_the_workers_request(monkeypatch) -> None:
    agent = DeepAgent(AgentCard(name="spawn", description="test"))
    handler = TaskLoopEventHandler(agent)
    observed = asyncio.get_running_loop().create_future()
    source = _request(1)
    source_sid = "child-source"
    source_request = "request-source"

    async def observe(_query):
        observed.set_result((
            get_bound_root_span(),
            get_root_span(session_id=source_sid),
            get_current_request_id(),
        ))

    monkeypatch.setattr(agent, "schedule_auto_invoke_on_spawn_done", observe)
    with bind_root_span_context(source, session_id=source_sid, request_id=source_request):
        await handler._complete_session_spawn("task", SimpleNamespace(event=TaskCompletionEvent()), is_error=False)
        assert await asyncio.wait_for(observed, 2) == (None, None, "")
        assert get_bound_root_span() is source
        assert get_current_request_id() == source_request


@pytest.mark.asyncio
async def test_internal_follow_up_does_not_inherit_the_supervisor_root():
    agent = DeepAgent(AgentCard(name="follow-ups", description="test"))
    agent._loop_controller = Mock()
    agent._loop_controller.drain_follow_up.return_value = ["auto"]
    with bind_root_span_context(_request(1), session_id="supervisor-child", request_id="supervisor-request"):
        await agent._promote_loop_follow_ups()
    work = agent._event_manager.next_work()
    assert work.request_id is None
    assert work.root_context == (None, "", "")


@pytest.mark.parametrize("follow_up", [True, False])
def test_continuation_keeps_the_original_request(follow_up, monkeypatch):
    agent = DeepAgent(AgentCard(name="continuation", description="test"))
    state = SimpleNamespace(pending_follow_ups=["next"] if follow_up else [])
    monkeypatch.setattr(agent, "load_state", lambda _: state)
    monkeypatch.setattr(agent, "save_state", lambda *_: None)
    monkeypatch.setattr(agent, "_has_remaining_tasks", lambda _: not follow_up)
    root = _request(1)
    root_context = (root, "child-continuation", "request-continuation")
    with bind_root_span_context(root, session_id=root_context[1], request_id=root_context[2]):
        work = RoundWorkItem.user(request_id="A", inputs={"query": "first"})
    with bind_root_span_context(_request(2), session_id="next-child", request_id="next-request"):
        continuation = agent._build_interaction_next_work(
            work=work, result={}, session=Mock(), coordinator=Mock(is_aborted=False),
            controller=SimpleNamespace(drain_follow_up=lambda: []),
        )
    assert continuation.request_id == "A"
    assert continuation.root_context == root_context
    assert continuation.is_follow_up is follow_up
    assert not continuation.reset_loop
    assert continuation.query == ("next" if follow_up else "first")
    assert work.query == "first"
