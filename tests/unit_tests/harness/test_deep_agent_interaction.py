# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tests for the session-scoped DeepAgent interaction entrypoint."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from openjiuwen.core.session import InteractiveInput
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.harness.deep_agent import DeepAgent
from openjiuwen.harness.schema.interaction import (
    ActiveInteractionRound,
    InputDispatchMode,
    RoundWorkItem,
    SendInputRequest,
)


@pytest.mark.asyncio
async def test_send_input_queues_interactive_input_as_interrupt_resume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test"))
    agent._interaction_started = True
    monkeypatch.setattr(agent, "_notify_work", MagicMock())
    interactive_input = InteractiveInput()
    interactive_input.update("call_123", {"action": "allow_once"})

    await agent.send_input(
        SendInputRequest(
            request_id="resume-1",
            inputs={"query": interactive_input},
        )
    )

    work = agent._event_manager.next_work()
    assert work is not None
    assert isinstance(work.query, InteractiveInput)
    assert work.query.user_inputs == {
        "call_123": {"action": "allow_once"},
    }
    assert work.reset_loop is False


@pytest.mark.asyncio
@pytest.mark.parametrize("original_drained", [False, True])
async def test_interrupt_resume_preserves_tool_result_and_answer_across_stream_close(monkeypatch, original_drained):
    agent = DeepAgent(AgentCard(name="deep", description="test"))
    agent._interaction_started = True
    monkeypatch.setattr(agent, "_notify_work", MagicMock())
    original = await agent.attach_output()
    await agent._interaction_output.emit("approval card")
    await agent._interaction_output.finish_current()
    assert await anext(original) == "approval card"
    if original_drained:
        assert await anext(original, None) is None

    reply = InteractiveInput()
    reply.update("call", {"approved": True})
    resumed = await agent.send_interrupt_input(SendInputRequest(request_id="reply", inputs={"query": reply}))
    assert (resumed is not None) == original_drained
    assert agent._event_manager.next_work().request_id == "reply"

    await agent._interaction_output.emit("tool result")
    await agent._interaction_output.emit("answer")
    await agent._interaction_output.finish_current()
    reader = resumed if resumed is not None else original
    assert await asyncio.wait_for(anext(reader), 1) == "tool result"
    assert await asyncio.wait_for(anext(reader), 1) == "answer"
    assert await asyncio.wait_for(anext(reader, None), 1) is None


@pytest.mark.asyncio
async def test_resume_keeps_reader_that_already_dequeued_old_end_marker(monkeypatch):
    agent = DeepAgent(AgentCard(name="deep", description="test"))
    agent._interaction_started = True
    monkeypatch.setattr(agent, "_notify_work", MagicMock())
    reader = await agent.attach_output()
    output = agent._interaction_output
    await output.finish_current()
    dequeued, proceed = asyncio.Event(), asyncio.Event()
    wait_for_item = output._wait_for_item

    async def pause_after_dequeue(lease):
        item = await wait_for_item(lease)
        if not dequeued.is_set():
            dequeued.set()
            await proceed.wait()
        return item

    monkeypatch.setattr(output, "_wait_for_item", pause_after_dequeue)
    reading = asyncio.create_task(anext(reader))
    try:
        await asyncio.wait_for(dequeued.wait(), 1)
        reply = InteractiveInput()
        reply.update("call", {"approved": True})
        assert await agent.send_interrupt_input(SendInputRequest(request_id="reply", inputs={"query": reply})) is None
        await output.emit("tool result")
        await output.emit("answer")
        await output.finish_current()
        proceed.set()

        assert await asyncio.wait_for(reading, 1) == "tool result"
        assert await asyncio.wait_for(anext(reader), 1) == "answer"
        assert await asyncio.wait_for(anext(reader, None), 1) is None
    finally:
        if not reading.done():
            reading.cancel()
        await asyncio.gather(reading, return_exceptions=True)
        await output.shutdown()


@pytest.mark.asyncio
async def test_send_input_preserves_text_validation_and_queueing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test"))
    agent._interaction_started = True
    monkeypatch.setattr(agent, "_notify_work", MagicMock())

    with pytest.raises(ValueError, match="non-empty string or InteractiveInput"):
        await agent.send_input(SendInputRequest(request_id="empty-1", inputs={"query": ""}))

    await agent.send_input(SendInputRequest(request_id="text-1", inputs={"query": "continue"}))

    work = agent._event_manager.next_work()
    assert work is not None
    assert work.query == "continue"
    assert work.reset_loop is True


@pytest.mark.parametrize("mode", list(InputDispatchMode))
@pytest.mark.asyncio
async def test_send_input_ignores_dispatch_mode_for_interrupt_resume(
    mode: InputDispatchMode,
) -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test"))
    agent._interaction_started = True
    interactive_input = InteractiveInput()
    interactive_input.update("call_123", {"action": "allow_once"})

    await agent.send_input(
        SendInputRequest(
            request_id="resume-1",
            inputs={"query": interactive_input},
            mode=mode,
        )
    )

    work = agent._event_manager.next_work()
    assert work is not None
    assert isinstance(work.query, InteractiveInput)
    assert work.query.user_inputs == interactive_input.user_inputs
    assert work.reset_loop is False


@pytest.mark.asyncio
async def test_run_one_round_uses_single_round_path_for_interrupt_resume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test"))
    interactive_input = InteractiveInput()
    interactive_input.update("call_123", {"action": "allow_once"})
    work = RoundWorkItem.user(
        request_id="resume-1",
        inputs={"query": interactive_input},
        reset_loop=False,
    )
    session = MagicMock()
    session.commit = AsyncMock()
    coordinator = MagicMock()
    controller = MagicMock()
    controller.submit_round = AsyncMock()
    result = {"result_type": "answer", "output": "resumed"}
    react_agent = MagicMock()
    react_agent.invoke = AsyncMock(return_value=result)
    save_contexts = AsyncMock()
    react_agent.context_engine.save_contexts = save_contexts
    agent._react_agent = react_agent
    write_result = AsyncMock()
    build_next_work = AsyncMock(return_value=None)

    monkeypatch.setattr(
        agent,
        "prepare_interaction_task_loop",
        AsyncMock(return_value=(coordinator, controller)),
    )
    monkeypatch.setattr(agent, "_write_round_result_to_stream", write_result)
    monkeypatch.setattr(agent, "_build_interaction_next_work", build_next_work)
    monkeypatch.setattr(agent, "save_state", MagicMock())
    monkeypatch.setattr(agent, "clear_state", MagicMock())

    outcome = await agent.run_one_round(work, "task-1", session)

    effective_inputs = react_agent.invoke.await_args.args[0]
    assert isinstance(effective_inputs["query"], InteractiveInput)
    assert effective_inputs["query"].user_inputs == interactive_input.user_inputs
    coordinator.reset.assert_not_called()
    controller.submit_round.assert_not_awaited()
    build_next_work.assert_not_called()
    write_result.assert_awaited_once_with(result, session)
    save_contexts.assert_awaited_once_with(session)
    session.commit.assert_awaited_once()
    assert outcome.error_code is None


@pytest.mark.parametrize("has_context_engine", [True, False])
@pytest.mark.asyncio
async def test_run_one_round_saves_context_for_non_assistant_result(
    monkeypatch: pytest.MonkeyPatch,
    has_context_engine: bool,
) -> None:
    """Round-end persistence also covers terminal tool results and test doubles."""
    agent = DeepAgent(AgentCard(name="deep", description="test"))
    work = RoundWorkItem.user(
        request_id="tool-result-1",
        inputs={"query": "run"},
        reset_loop=False,
    )
    session = MagicMock()
    session.commit = AsyncMock()
    controller = MagicMock()
    controller.submit_round = AsyncMock()
    controller.wait_round_completion = AsyncMock(return_value={"result_type": "tool", "output": "done"})
    react_agent = MagicMock()
    save_contexts = AsyncMock()
    if has_context_engine:
        react_agent.context_engine.save_contexts = save_contexts
    else:
        del react_agent.context_engine
    agent._react_agent = react_agent

    monkeypatch.setattr(
        agent,
        "prepare_interaction_task_loop",
        AsyncMock(return_value=(MagicMock(), controller)),
    )
    monkeypatch.setattr(agent, "_build_interaction_next_work", AsyncMock(return_value=None))
    monkeypatch.setattr(agent, "_write_round_result_to_stream", AsyncMock())
    monkeypatch.setattr(agent, "save_state", MagicMock())
    monkeypatch.setattr(agent, "clear_state", MagicMock())

    outcome = await agent.run_one_round(work, "task-tool-result", session)

    assert outcome.error_code is None
    if has_context_engine:
        save_contexts.assert_awaited_once_with(session)
    session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancel_active_round_does_not_block_on_slow_cancel_task() -> None:
    """abort first; cancel_task wait is bounded so overwrite is not stuck."""
    agent = DeepAgent(AgentCard(name="deep", description="test"))
    agent._interaction_started = True
    agent._interaction_session = MagicMock()
    agent.abort = AsyncMock()

    async def _slow_cancel_task(_task_id: str):
        await asyncio.sleep(10)

    scheduler = MagicMock()
    scheduler.cancel_task = _slow_cancel_task
    controller = MagicMock()
    controller.task_scheduler = scheduler
    agent._loop_controller = controller

    work = RoundWorkItem(
        kind="goal",
        request_id="req-cancel",
        inputs={"query": "overwrite me"},
        context={"goal_id": "g1", "revision": 1},
    )
    agent._active_interaction_round = ActiveInteractionRound(
        work=work,
        task_id="task-slow",
    )

    async def _noop_round():
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            raise

    agent._interaction_round_task = asyncio.create_task(_noop_round())

    started = asyncio.get_running_loop().time()
    await agent._cancel_active_round(
        reason="goal_overwrite",
        wait_timeout=0.05,
    )
    elapsed = asyncio.get_running_loop().time() - started

    agent.abort.assert_awaited_once()
    assert elapsed < 1.0
    assert agent._interaction_round_task.cancelled() or agent._interaction_round_task.done()
