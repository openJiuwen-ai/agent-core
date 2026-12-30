# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tests for the session-scoped DeepAgent interaction entrypoint."""

from __future__ import annotations

import ast
import asyncio
import inspect
import textwrap
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from openjiuwen.core.events.builtins.event_types.turn import (
    TURN_COMPLETE,
    TURN_START,
    TurnCompleteInput,
    TurnCompleteOutput,
    TurnStartInput,
    TurnStartOutput,
)
from openjiuwen.core.events.types import HandlerLevel
from openjiuwen.core.runner import Runner
from openjiuwen.core.session import InteractiveInput
from openjiuwen.core.session import get_current_session as get_current_agent_session
from openjiuwen.core.session.agent import Session
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.extensions.observability.span_context import (
    advance_context_window,
    begin_trajectory_execution,
    current_context_window_messages,
    current_trajectory_execution,
    finish_trajectory_execution,
    is_trajectory_execution_active,
    next_trajectory_subject_position,
    trajectory_producer,
)
from openjiuwen.harness.deep_agent import DeepAgent
from openjiuwen.harness.goal.schema import GoalStatus
from openjiuwen.harness.schema.config import DeepAgentConfig
from openjiuwen.harness.schema.interaction import (
    ActiveInteractionRound,
    InputDispatchMode,
    InteractionEvent,
    InteractionPhase,
    RoundOutcome,
    RoundWorkItem,
    SendInputRequest,
)
from openjiuwen.harness.tools.subagent.session_tools import SessionToolkit
from openjiuwen.harness.tools.worktree import session as worktree_session_state
from openjiuwen.harness.tools.worktree.models import WorktreeSession
from openjiuwen.harness.tools.worktree.session import (
    get_current_session,
    set_current_session,
)
from tests.unit_tests.agent_teams.harness.fixtures import (
    FakeReactAgent,
)
from tests.unit_tests.core.events.conftest import build_extension_bus, harness_runner


@pytest.mark.asyncio
async def test_start_initializes_context_before_scheduler_tasks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A scheduler created during start shares the pre-created mutable holder."""
    agent = DeepAgent(AgentCard(name="deep", description="test"))
    monkeypatch.setattr(agent, "register_rail", AsyncMock())

    scheduler_release = asyncio.Event()
    scheduler_task: asyncio.Task[None] | None = None
    active = WorktreeSession(
        original_cwd="/repo",
        worktree_path="/repo/.worktrees/shared",
        worktree_name="shared",
    )

    async def scheduler() -> None:
        await scheduler_release.wait()
        set_current_session(active)

    async def prepare_interaction_task_loop(_session):
        nonlocal scheduler_task
        scheduler_task = asyncio.create_task(scheduler())
        return MagicMock(), MagicMock()

    async def forward_session_stream() -> None:
        return

    monkeypatch.setattr(
        agent,
        "prepare_interaction_task_loop",
        prepare_interaction_task_loop,
    )
    monkeypatch.setattr(agent, "_forward_session_stream", forward_session_stream)
    monkeypatch.setattr(agent, "_ensure_supervisor_running", MagicMock())

    token = worktree_session_state._state.set(None)
    try:
        session = MagicMock()
        session.get_session_id.return_value = "shared-holder-session"
        await agent.start(session=session)

        assert scheduler_task is not None
        scheduler_release.set()
        await scheduler_task
        assert get_current_session() is active
    finally:
        worktree_session_state._state.reset(token)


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

    await agent.send_input(SendInputRequest(request_id="text-2", inputs={"query": "next turn"}))
    next_work = agent._event_manager.next_work()
    assert next_work is not None
    assert next_work.request_id == "text-2"


@pytest.mark.asyncio
async def test_fresh_input_context_spans_enqueue_and_notification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test"))
    agent._interaction_started = True
    events: list[str] = []

    @asynccontextmanager
    async def fresh_context():
        events.append("enter")
        try:
            yield
        finally:
            events.append("exit")

    original_push = agent._event_manager.push_user

    def push_user(work: RoundWorkItem) -> None:
        events.append("enqueue")
        original_push(work)

    agent.set_fresh_input_context_factory(fresh_context)
    monkeypatch.setattr(agent._event_manager, "push_user", push_user)
    monkeypatch.setattr(agent, "_notify_work", lambda: events.append("notify"))

    await agent.send_input(SendInputRequest(request_id="fresh-1", inputs={"query": "start"}))

    assert events == ["enter", "enqueue", "notify", "exit"]
    assert agent._event_manager.next_work().request_id == "fresh-1"


@pytest.mark.asyncio
async def test_continuation_inputs_bypass_fresh_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test"))
    agent._interaction_started = True

    @asynccontextmanager
    async def unexpected_context():
        raise AssertionError("continuation entered fresh context")
        yield

    agent.set_fresh_input_context_factory(unexpected_context)
    monkeypatch.setattr(agent, "_notify_work", MagicMock())

    resume = InteractiveInput()
    resume.update("call-1", {"action": "allow_once"})
    await agent.send_input(SendInputRequest(request_id="resume-1", inputs={"query": resume}))

    monkeypatch.setattr(agent, "_should_keep_interaction_open_locked", AsyncMock(return_value=True))
    await agent.send_input(SendInputRequest(request_id="follow-1", inputs={"query": "continue"}))

    loop = MagicMock()
    agent._loop_controller = loop
    agent._active_interaction_round = ActiveInteractionRound(
        work=RoundWorkItem.user(request_id="active", inputs={"query": "active"})
    )
    await agent.send_input(
        SendInputRequest(
            request_id="steer-1",
            inputs={"query": "adjust"},
            mode=InputDispatchMode.STEER,
        )
    )

    assert agent._event_manager.next_work().request_id == "resume-1"
    assert agent._event_manager.next_work().request_id == "follow-1"
    loop.enqueue_steer.assert_called_once_with("adjust")


@pytest.mark.asyncio
async def test_fresh_context_entry_failure_enqueues_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test"))
    agent._interaction_started = True

    @asynccontextmanager
    async def failing_context():
        raise RuntimeError("fresh_context_failed")
        yield

    agent.set_fresh_input_context_factory(failing_context)
    notify = MagicMock()
    monkeypatch.setattr(agent, "_notify_work", notify)

    with pytest.raises(RuntimeError, match="fresh_context_failed"):
        await agent.send_input(SendInputRequest(request_id="fresh-1", inputs={"query": "start"}))

    assert agent._event_manager.next_work() is None
    notify.assert_not_called()


@pytest.mark.asyncio
async def test_fresh_context_cancellation_enqueues_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test"))
    agent._interaction_started = True
    entered = asyncio.Event()
    release = asyncio.Event()

    @asynccontextmanager
    async def blocking_context():
        entered.set()
        await release.wait()
        yield

    agent.set_fresh_input_context_factory(blocking_context)
    notify = MagicMock()
    monkeypatch.setattr(agent, "_notify_work", notify)
    task = asyncio.create_task(agent.send_input(SendInputRequest(request_id="fresh-1", inputs={"query": "start"})))
    await entered.wait()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert agent._event_manager.next_work() is None
    notify.assert_not_called()


@pytest.mark.asyncio
async def test_enqueue_failure_exits_fresh_context_and_preserves_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test"))
    agent._interaction_started = True
    events: list[str] = []

    @asynccontextmanager
    async def fresh_context():
        events.append("enter")
        try:
            yield
        finally:
            events.append("exit")

    def fail_enqueue(_work: RoundWorkItem) -> None:
        events.append("enqueue")
        raise RuntimeError("enqueue_failed")

    agent.set_fresh_input_context_factory(fresh_context)
    monkeypatch.setattr(agent._event_manager, "push_user", fail_enqueue)

    with pytest.raises(RuntimeError, match="enqueue_failed"):
        await agent.send_input(SendInputRequest(request_id="fresh-1", inputs={"query": "start"}))

    assert events == ["enter", "enqueue", "exit"]


@pytest.mark.asyncio
async def test_fresh_context_factory_replacement_clear_and_stop_cleanup() -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test"))
    agent._interaction_started = True
    entered: list[str] = []

    def factory(name: str):
        @asynccontextmanager
        async def context():
            entered.append(name)
            yield

        return context

    agent.set_fresh_input_context_factory(factory("old"))
    agent.set_fresh_input_context_factory(factory("new"))
    await agent.send_input(SendInputRequest(request_id="fresh-1", inputs={"query": "start"}))
    agent._event_manager.next_work()
    agent.set_fresh_input_context_factory(None)
    await agent.send_input(SendInputRequest(request_id="fresh-2", inputs={"query": "continue"}))
    await agent.stop()

    assert entered == ["new"]
    assert agent._fresh_input_context_factory is None


@pytest.mark.asyncio
async def test_stop_drains_work_without_replacing_event_queues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test"))
    agent._interaction_started = True
    event_manager = agent._event_manager
    user_queue = event_manager._user_queue
    goal_queue = event_manager._goal_queue
    event_manager.push_user(RoundWorkItem.user(request_id="pending", inputs={"query": "pending"}))
    shutdown_entered = asyncio.Event()
    shutdown_release = asyncio.Event()

    async def shutdown():
        shutdown_entered.set()
        await shutdown_release.wait()

    cancel_active = AsyncMock()
    monkeypatch.setattr(agent._interaction_output, "shutdown", shutdown)
    monkeypatch.setattr(agent, "_cancel_active_round", cancel_active)

    stop_task = asyncio.create_task(agent.stop())
    await shutdown_entered.wait()
    event_manager.push_user(RoundWorkItem.user(request_id="during-stop", inputs={"query": "late"}))
    shutdown_release.set()
    await stop_task

    assert agent._event_manager is event_manager
    assert event_manager._user_queue is user_queue
    assert event_manager._goal_queue is goal_queue
    assert event_manager.next_work() is None
    cancel_active.assert_awaited_once_with(reason="stop")


def test_interaction_phase_transition_keeps_terminal_absorbing() -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test"))

    assert agent._try_transition_interaction_phase(InteractionPhase.RUNNING) is True
    assert agent.phase is InteractionPhase.RUNNING
    assert agent._try_transition_interaction_phase(InteractionPhase.IDLE) is True
    assert agent.phase is InteractionPhase.IDLE
    assert agent._try_transition_interaction_phase(InteractionPhase.TERMINATED) is True
    assert agent._try_transition_interaction_phase(InteractionPhase.TERMINATED) is True
    assert agent._try_transition_interaction_phase(InteractionPhase.IDLE) is False
    assert agent._try_transition_interaction_phase(InteractionPhase.RUNNING) is False
    assert agent.phase is InteractionPhase.TERMINATED
    with pytest.raises(TypeError, match="must be InteractionPhase"):
        agent._try_transition_interaction_phase("idle")  # type: ignore[arg-type]


def test_interaction_phase_has_only_initial_and_transition_writers() -> None:
    tree = ast.parse(textwrap.dedent(inspect.getsource(DeepAgent)))
    writers: set[str] = set()
    for member in tree.body[0].body:
        if not isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for node in ast.walk(member):
            targets: list[ast.expr] = []
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = list(node.targets) if isinstance(node, ast.Assign) else [node.target]
            elif isinstance(node, ast.AugAssign):
                targets = [node.target]
            if any(
                isinstance(target, ast.Attribute)
                and target.attr == "_interaction_phase"
                for target in targets
            ):
                writers.add(member.name)

    assert writers == {"__init__", "_try_transition_interaction_phase"}


@pytest.mark.asyncio
async def test_stop_retires_unstarted_agent_before_default_session_creation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import openjiuwen.harness.deep_agent as deep_agent_module

    agent = DeepAgent(AgentCard(name="deep", description="test"))
    create_session = MagicMock()
    monkeypatch.setattr(deep_agent_module, "create_agent_session", create_session)

    await agent.stop()

    with pytest.raises(RuntimeError, match="interaction_terminated"):
        await agent.start()
    create_session.assert_not_called()


@pytest.mark.parametrize("blocked_stage", ["pre_run", "prepare", "register"])
@pytest.mark.asyncio
async def test_stop_waits_for_in_progress_start_setup(
    monkeypatch: pytest.MonkeyPatch,
    blocked_stage: str,
) -> None:
    import openjiuwen.harness.deep_agent as deep_agent_module

    agent = DeepAgent(AgentCard(name="deep", description="test"))
    session = MagicMock()
    session.get_session_id.return_value = "serialized-start"
    session.close_stream = AsyncMock()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def block(*_args, **_kwargs):
        entered.set()
        await release.wait()

    session.pre_run = block if blocked_stage == "pre_run" else AsyncMock()

    async def prepare(_session):
        if blocked_stage == "prepare":
            await block()

    async def register(_rail):
        if blocked_stage == "register":
            await block()

    monkeypatch.setattr(deep_agent_module, "create_agent_session", MagicMock(return_value=session))
    monkeypatch.setattr(agent, "prepare_interaction_task_loop", prepare)
    monkeypatch.setattr(agent, "register_rail", register)
    monkeypatch.setattr(agent, "_forward_session_stream", AsyncMock())
    monkeypatch.setattr(agent, "_ensure_supervisor_running", MagicMock())
    start_task = asyncio.create_task(
        agent.start(session=None if blocked_stage == "pre_run" else session)
    )
    await asyncio.wait_for(entered.wait(), timeout=5)

    stop_task = asyncio.create_task(agent.stop())
    await asyncio.sleep(0)
    assert not stop_task.done()
    release.set()
    await start_task
    await stop_task

    assert agent.interaction_started is False
    assert agent.phase is InteractionPhase.TERMINATED


@pytest.mark.asyncio
async def test_same_session_start_waits_for_stop_then_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test"))
    agent._interaction_started = True
    agent._bound_session_id = "same-session"
    session = MagicMock()
    session.get_session_id.return_value = "same-session"
    shutdown_entered = asyncio.Event()
    shutdown_release = asyncio.Event()

    async def shutdown():
        shutdown_entered.set()
        await shutdown_release.wait()

    monkeypatch.setattr(agent._interaction_output, "shutdown", shutdown)
    stop_task = asyncio.create_task(agent.stop())
    await shutdown_entered.wait()
    assert agent.interaction_started is True
    assert agent.phase is InteractionPhase.TERMINATED
    start_task = asyncio.create_task(agent.start(session=session))
    await asyncio.sleep(0)
    assert not start_task.done()

    shutdown_release.set()
    await stop_task
    with pytest.raises(RuntimeError, match="interaction_terminated"):
        await start_task


@pytest.mark.asyncio
async def test_unstarted_execute_round_has_no_side_effects() -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test"))
    work = RoundWorkItem.user(request_id="unstarted", inputs={"query": "ignored"})

    await agent._execute_round(work)

    assert agent.phase is InteractionPhase.IDLE
    assert agent.active_round is None
    assert agent._event_manager.active_work is None


@pytest.mark.asyncio
async def test_stop_while_waiting_for_send_lock_prevents_late_enqueue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test"))
    agent._interaction_started = True
    notify = MagicMock()
    send_user = AsyncMock()
    monkeypatch.setattr(agent, "_notify_work", notify)
    monkeypatch.setattr(agent, "_send_user", send_user)
    await agent._interaction_send_lock.acquire()
    task = asyncio.create_task(agent.send_input(SendInputRequest(request_id="late", inputs={"query": "late"})))
    await asyncio.sleep(0)

    await agent.stop()
    agent._interaction_send_lock.release()

    with pytest.raises(RuntimeError, match="interaction_terminated"):
        await task
    send_user.assert_not_awaited()
    assert agent._event_manager.next_work() is None
    notify.assert_not_called()


@pytest.mark.asyncio
async def test_stop_while_waiting_for_control_lock_prevents_resume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test"))
    agent._interaction_started = True
    notify = MagicMock()
    monkeypatch.setattr(agent, "_notify_work", notify)
    resume = InteractiveInput()
    resume.update("call-1", {"action": "allow_once"})
    await agent._interaction_control_lock.acquire()
    task = asyncio.create_task(agent.send_input(SendInputRequest(request_id="late-resume", inputs={"query": resume})))
    for _ in range(10):
        if agent._interaction_send_lock.locked():
            break
        await asyncio.sleep(0)
    assert agent._interaction_send_lock.locked()

    await agent.stop()
    agent._interaction_control_lock.release()

    with pytest.raises(RuntimeError, match="interaction_terminated"):
        await task
    assert agent._event_manager.next_work() is None
    notify.assert_not_called()


@pytest.mark.asyncio
async def test_stop_during_fresh_context_entry_prevents_late_enqueue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test"))
    agent._interaction_started = True
    entered = asyncio.Event()
    release = asyncio.Event()
    exited = asyncio.Event()

    @asynccontextmanager
    async def blocking_context():
        entered.set()
        await release.wait()
        try:
            yield
        finally:
            exited.set()

    agent.set_fresh_input_context_factory(blocking_context)
    notify = MagicMock()
    monkeypatch.setattr(agent, "_notify_work", notify)
    task = asyncio.create_task(agent.send_input(SendInputRequest(request_id="late-fresh", inputs={"query": "late"})))
    await entered.wait()

    await agent.stop()
    release.set()

    with pytest.raises(RuntimeError, match="interaction_terminated"):
        await task
    assert exited.is_set()
    assert agent._event_manager.next_work() is None
    notify.assert_not_called()


@pytest.mark.asyncio
async def test_stop_prevents_active_round_from_requeueing_next_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test"))
    agent._interaction_started = True
    agent._interaction_session = MagicMock()
    round_entered = asyncio.Event()
    round_release = asyncio.Event()
    shutdown_entered = asyncio.Event()
    shutdown_release = asyncio.Event()
    next_work = RoundWorkItem.user(request_id="next", inputs={"query": "next"})

    async def run_one_round(*_args):
        round_entered.set()
        await round_release.wait()
        return RoundOutcome(next_work=next_work)

    async def shutdown():
        shutdown_entered.set()
        await shutdown_release.wait()

    monkeypatch.setattr(agent, "run_one_round", run_one_round)
    monkeypatch.setattr(agent._interaction_output, "has_consumer", lambda: True)
    monkeypatch.setattr(agent._interaction_output, "shutdown", shutdown)
    monkeypatch.setattr(agent, "_emit_round_boundary", AsyncMock(return_value=True))
    work = RoundWorkItem.user(request_id="active", inputs={"query": "active"})
    round_task = asyncio.create_task(agent._execute_round(work))
    await round_entered.wait()

    stop_task = asyncio.create_task(agent.stop())
    await shutdown_entered.wait()
    round_release.set()
    await round_task
    shutdown_release.set()
    await stop_task

    assert agent.phase is InteractionPhase.TERMINATED
    assert agent._event_manager.next_work() is None


@pytest.mark.asyncio
async def test_finishing_old_goal_output_does_not_close_a_replacement_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test"))
    output = agent._interaction_output
    old_lease = await output.attach()
    assert old_lease is not None
    entered = asyncio.Event()
    release = asyncio.Event()
    emit = output.emit

    async def delay_old_emit(item: Any, *, expected_token: str | None = None) -> None:
        if expected_token == old_lease.token:
            entered.set()
            await release.wait()
        await emit(item, expected_token=expected_token)

    monkeypatch.setattr(output, "emit", delay_old_emit)
    agent._emit_interaction_event(InteractionEvent.goal_updated({"goal_id": "old"}))
    await asyncio.wait_for(entered.wait(), timeout=1)
    close_old = asyncio.create_task(agent._finish_interaction_output(old_lease))
    await asyncio.sleep(0)
    try:
        assert not close_old.done()
        assert await output.detach(old_lease.token)
        new_lease = await output.attach()
        assert new_lease is not None
    finally:
        release.set()
        await asyncio.wait_for(close_old, timeout=1)

    assert not new_lease.finishing
    agent._emit_interaction_event(InteractionEvent.goal_updated({"goal_id": "new"}))
    await agent._finish_interaction_output(new_lease)
    update = await asyncio.wait_for(agent.next_output(new_lease), timeout=1)
    assert update.payload == {"goal": {"goal_id": "new"}}
    assert await asyncio.wait_for(agent.next_output(new_lease), timeout=1) is None


@pytest.mark.asyncio
async def test_stop_during_attach_await_prevents_goal_requeue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test"))
    agent._interaction_started = True
    attach_entered = asyncio.Event()
    attach_release = asyncio.Event()
    load_goal = MagicMock()
    agent.goal_manager = MagicMock()

    async def blocking_attach():
        attach_entered.set()
        await attach_release.wait()
        return MagicMock()

    monkeypatch.setattr(agent, "_attach_output_locked", blocking_attach)
    monkeypatch.setattr(agent, "_load_goal_record_locked", load_goal)
    attach_task = asyncio.create_task(agent.attach_output())
    await attach_entered.wait()

    await agent.stop()
    attach_release.set()

    with pytest.raises(RuntimeError, match="interaction_terminated"):
        await attach_task
    load_goal.assert_not_called()
    assert agent._event_manager.next_work() is None


@pytest.mark.asyncio
async def test_supervisor_cannot_restore_idle_after_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test"))
    agent._interaction_started = True
    close_entered = asyncio.Event()
    close_release = asyncio.Event()

    async def blocking_close():
        close_entered.set()
        await close_release.wait()

    monkeypatch.setattr(agent._interaction_output, "has_consumer", lambda: True)
    monkeypatch.setattr(agent, "_close_idle_output_if_finished", blocking_close)
    supervisor_task = asyncio.create_task(agent._supervisor_loop())
    await close_entered.wait()

    await agent.stop()
    close_release.set()
    await supervisor_task

    assert agent.phase is InteractionPhase.TERMINATED
    with pytest.raises(RuntimeError, match="interaction_terminated"):
        await agent.send_input(SendInputRequest(request_id="late", inputs={"query": "late"}))
    with pytest.raises(RuntimeError, match="interaction_terminated"):
        await agent.attach_output()


@pytest.mark.asyncio
async def test_supervisor_exception_cannot_restore_idle_after_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test"))
    agent._interaction_started = True
    promote_entered = asyncio.Event()
    promote_release = asyncio.Event()

    async def failing_promote():
        promote_entered.set()
        await promote_release.wait()
        raise RuntimeError("promote_failed")

    monkeypatch.setattr(agent._interaction_output, "has_consumer", lambda: True)
    monkeypatch.setattr(agent, "_promote_loop_follow_ups", failing_promote)
    supervisor_task = asyncio.create_task(agent._supervisor_loop())
    await promote_entered.wait()

    await agent.stop()
    promote_release.set()
    await supervisor_task

    assert agent.phase is InteractionPhase.TERMINATED


@pytest.mark.asyncio
async def test_fresh_context_cannot_suppress_enqueue_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test"))
    agent._interaction_started = True
    primary_error = RuntimeError("enqueue_failed")

    class SuppressingContext:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *_args):
            return True

    agent.set_fresh_input_context_factory(SuppressingContext)
    monkeypatch.setattr(
        agent._event_manager,
        "push_user",
        MagicMock(side_effect=primary_error),
    )

    with pytest.raises(RuntimeError) as raised:
        await agent.send_input(SendInputRequest(request_id="fresh", inputs={"query": "start"}))
    assert raised.value is primary_error


@pytest.mark.parametrize("exit_error_type", [RuntimeError, asyncio.CancelledError])
@pytest.mark.asyncio
async def test_fresh_context_exit_error_cannot_replace_enqueue_error(
    monkeypatch: pytest.MonkeyPatch,
    exit_error_type: type[BaseException],
) -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test"))
    agent._interaction_started = True
    primary_error = RuntimeError("enqueue_failed")
    exit_error = exit_error_type("exit_failed")

    class FailingExitContext:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *_args):
            raise exit_error

    agent.set_fresh_input_context_factory(FailingExitContext)
    monkeypatch.setattr(
        agent._event_manager,
        "push_user",
        MagicMock(side_effect=primary_error),
    )

    with pytest.raises(RuntimeError) as raised:
        await agent.send_input(SendInputRequest(request_id="fresh", inputs={"query": "start"}))
    assert raised.value is primary_error
    assert raised.value.__cause__ is exit_error


@pytest.mark.asyncio
async def test_task_cancellation_during_context_exit_cannot_replace_enqueue_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test"))
    agent._interaction_started = True
    primary_error = RuntimeError("enqueue_failed")
    exit_entered = asyncio.Event()

    class BlockingExitContext:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *_args):
            exit_entered.set()
            await asyncio.Event().wait()

    agent.set_fresh_input_context_factory(BlockingExitContext)
    monkeypatch.setattr(
        agent._event_manager,
        "push_user",
        MagicMock(side_effect=primary_error),
    )
    send_task = asyncio.create_task(
        agent.send_input(SendInputRequest(request_id="fresh", inputs={"query": "start"}))
    )
    await exit_entered.wait()

    send_task.cancel()
    with pytest.raises(RuntimeError) as raised:
        await send_task
    assert raised.value is primary_error
    assert isinstance(raised.value.__cause__, asyncio.CancelledError)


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
    session = Session(session_id="resume-1")
    coordinator = MagicMock()
    controller = MagicMock()
    controller.submit_round = AsyncMock()
    result = {"result_type": "answer", "output": "resumed"}
    react_agent = MagicMock()
    react_agent.invoke = AsyncMock(return_value=result)
    agent._react_agent = react_agent
    write_result = AsyncMock()
    build_next_work = MagicMock(return_value=None)

    monkeypatch.setattr(agent, "_ensure_initialized", AsyncMock())
    monkeypatch.setattr(agent, "_sync_expert_role_attachment", AsyncMock())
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
    assert react_agent.invoke.await_args.kwargs == {"_streaming": True}
    coordinator.reset.assert_not_called()
    controller.submit_round.assert_not_awaited()
    build_next_work.assert_not_called()
    write_result.assert_awaited_once_with(result, session)
    assert outcome.error_code is None


@pytest.mark.asyncio
@pytest.mark.parametrize("result_type, waiting", [("answer", False), ("interrupt", True)])
async def test_resume_preserves_input_status_when_output_fails(
    monkeypatch: pytest.MonkeyPatch, result_type: str, waiting: bool,
) -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test"))
    session = Session(session_id="resume-output-error")
    reply = InteractiveInput()
    reply.update("call-1", {"action": "allow_once"})
    work = RoundWorkItem.user(request_id="reply", inputs={"query": reply}, reset_loop=False)
    monkeypatch.setattr(agent, "_ensure_initialized", AsyncMock())
    monkeypatch.setattr(agent, "prepare_interaction_task_loop", AsyncMock(return_value=(MagicMock(), MagicMock())))
    monkeypatch.setattr(agent, "_sync_expert_role_attachment", AsyncMock())
    monkeypatch.setattr(agent, "_run_single_round_invoke", AsyncMock(return_value={"result_type": result_type}))
    monkeypatch.setattr(agent, "_write_round_result_to_stream", AsyncMock(side_effect=OSError("output failed")))

    outcome = await agent.run_one_round(work, "task-1", session)

    assert outcome.error_code == "round_execution_error"
    assert outcome.error_message == "output failed"
    assert outcome.waiting_for_input is waiting


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["host turn_id must not be rewritten", ""])
async def test_run_one_round_keeps_exception_text(
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
) -> None:
    """Round failures keep the original exception text for execution.error."""
    agent = DeepAgent(AgentCard(name="deep", description="test"))
    session = Session(session_id="round-error")

    monkeypatch.setattr(agent, "_ensure_initialized", AsyncMock())
    monkeypatch.setattr(
        agent,
        "prepare_interaction_task_loop",
        AsyncMock(side_effect=RuntimeError(reason)),
    )

    outcome = await agent.run_one_round(
        RoundWorkItem.user(request_id="user-1", inputs={"query": "hello"}),
        "task-1",
        session,
    )

    assert outcome.next_work is None
    assert outcome.error_code == "round_execution_error"
    assert outcome.waiting_for_input is None
    assert outcome.error_message == (reason or "interaction round execution failed")
    assert agent._invoke_active is False


@pytest.mark.asyncio
async def test_forged_turn_start_returns_one_error_answer() -> None:
    """A rejected user turn must reach the answer stream before the model runs."""
    async def forge_id(event, ops, event_next):
        return TurnStartOutput(turn_id="forged")

    bus = await build_extension_bus()
    bus.register_event_handler(TURN_START, forge_id, {}, HandlerLevel.USER)
    async with harness_runner(bus=bus):
        agent = DeepAgent(AgentCard(name="forged-turn", description="test"))
        agent.configure(DeepAgentConfig(enable_task_loop=True))
        fake = FakeReactAgent(agent.card)
        agent.set_react_agent(fake, initialized=True)
        try:
            await agent.start()
            stream = await agent.attach_output()
            assert stream is not None
            await agent.send_input(SendInputRequest(request_id="first", inputs={"query": "hello"}))
            chunks = [chunk async for chunk in stream]
            assert fake.invocations == []
            assert [chunk.type for chunk in chunks] == ["answer"]
            assert chunks[0].payload["result_type"] == "error"
            assert "turn.start cannot rewrite turn_id" in chunks[0].payload["output"]
        finally:
            await agent.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["goal", "active_goal", "queued", "pending_input", "follow_up", "no_writer", "write_failure"],
)
async def test_turn_start_failure_keeps_execution_error_for_shared_or_unwritable_stream(
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test"))
    agent._interaction_started = True
    agent._interaction_session = Session(session_id="shared-turn")
    await agent._interaction_output.attach()
    inputs = {"query": "hello"}
    work = RoundWorkItem.user(request_id="user", inputs=inputs, reset_loop=case != "follow_up")
    if case in {"goal", "active_goal"}:
        agent.goal_manager = MagicMock()
        agent.goal_manager.begin_attempt = AsyncMock()
        agent.goal_manager.get_store.return_value.load.return_value.status = GoalStatus.ACTIVE
        if case == "goal":
            work = RoundWorkItem.goal(inputs=inputs, goal_id="goal", revision=1, session_id="shared-turn")
    if case == "queued":
        agent._event_manager.push_user(RoundWorkItem.user(request_id="next", inputs=inputs))
    if case == "pending_input":
        agent._loop_controller = MagicMock()
        agent._loop_controller.has_follow_up.return_value = True
    writer = AsyncMock(side_effect=RuntimeError("write failed"))
    if case != "no_writer":
        agent._react_agent = MagicMock(write_invoke_result_to_stream=writer)
    monkeypatch.setattr(agent, "_ensure_initialized", AsyncMock())
    monkeypatch.setattr(agent, "prepare_interaction_task_loop", AsyncMock(return_value=(MagicMock(), MagicMock())))
    monkeypatch.setattr(agent, "_bind_turn_state", AsyncMock(side_effect=ValueError("binding failed")))
    monkeypatch.setattr(agent, "_emit_round_boundary", AsyncMock(return_value=True))
    errors = []
    monkeypatch.setattr(agent, "_emit_interaction_event", errors.append)

    await agent._execute_round(work)

    if case == "write_failure":
        writer.assert_awaited_once()
    else:
        writer.assert_not_awaited()
    assert [event.payload for event in errors] == [{"code": "round_execution_error", "message": "binding failed"}]
    if agent.goal_manager is not None:
        agent.goal_manager.ensure_active_goal_work_locked.assert_not_called()


@pytest.mark.asyncio
async def test_run_one_round_starts_new_turn_and_resume_preserves_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = DeepAgent(AgentCard(name="deep", description="test"))
    session = Session(session_id="round-turn")
    coordinator = MagicMock()
    controller = MagicMock()
    controller.submit_round = AsyncMock()
    controller.wait_round_completion = AsyncMock(
        return_value={"result_type": "answer", "output": "done"}
    )
    react_agent = MagicMock()
    react_agent.invoke = AsyncMock(
        return_value={"result_type": "answer", "output": "resumed"}
    )
    agent._react_agent = react_agent
    starts: list[TurnStartInput] = []
    completes: list[TurnCompleteInput] = []

    async def trigger(event, event_session):
        assert event_session is session
        assert get_current_agent_session() is session
        if event.event_type == TURN_START:
            persisted = agent.load_state(session).turn_state
            assert persisted is not None
            assert event.event_input.turn_id == persisted.turn_id
            controller.submit_round.assert_not_awaited()
            starts.append(event.event_input)
            return TurnStartOutput(turn_id=event.event_input.turn_id)
        assert event.event_type == TURN_COMPLETE
        completes.append(event.event_input)
        return TurnCompleteOutput(
            text=f"normalized-{len(completes)}",
            usage={"total_tokens": len(completes)},
        )

    bus = MagicMock()
    bus.trigger = trigger
    monkeypatch.setattr(
        Runner,
        "get_extension_bus",
        classmethod(lambda cls: bus),
    )
    write_result = AsyncMock()
    build_next_work = MagicMock(return_value=None)
    monkeypatch.setattr(agent, "_ensure_initialized", AsyncMock())
    monkeypatch.setattr(agent, "_sync_expert_role_attachment", AsyncMock())
    monkeypatch.setattr(
        agent,
        "prepare_interaction_task_loop",
        AsyncMock(return_value=(coordinator, controller)),
    )
    monkeypatch.setattr(
        agent,
        "_write_round_result_to_stream",
        write_result,
    )
    monkeypatch.setattr(
        agent,
        "_build_interaction_next_work",
        build_next_work,
    )

    await agent.run_one_round(
        RoundWorkItem.user(
            request_id="new-1",
            inputs={"query": "new work"},
        ),
        "task-1",
        session,
    )
    started = agent.load_state(session).turn_state
    assert started is not None
    assert started.step_index == 0
    assert starts == [TurnStartInput(turn_id=started.turn_id, text="new work")]
    first_result = {
        "result_type": "answer",
        "output": "normalized-1",
        "usage": {"total_tokens": 1},
    }
    assert completes == [
        TurnCompleteInput(
            turn_id=started.turn_id,
            reason="completed",
            answer="done",
        )
    ]
    write_result.assert_awaited_once_with(first_result, session)
    assert build_next_work.call_args.kwargs["result"] == first_result

    resume = InteractiveInput()
    resume.update("call-1", {"action": "allow_once"})
    await agent.run_one_round(
        RoundWorkItem.user(
            request_id="resume-1",
            inputs={"query": resume},
            reset_loop=False,
        ),
        "task-2",
        session,
    )

    assert agent.load_state(session).turn_state == started
    assert starts == [TurnStartInput(turn_id=started.turn_id, text="new work")]
    assert completes[-1].turn_id == started.turn_id
    assert write_result.await_args_list[-1].args == (
        {
            "result_type": "answer",
            "output": "normalized-2",
            "usage": {"total_tokens": 2},
        },
        session,
    )


@pytest.mark.asyncio
async def test_cancel_active_round_does_not_block_on_slow_cancel_task() -> None:
    """abort first; cancel_task wait is bounded so overwrite is not stuck."""
    import asyncio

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


@pytest.mark.asyncio
async def test_interaction_timeout_is_visible_and_cancels_real_executor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real task-loop kernel must not leave a timed-out executor running."""
    await Runner.start()
    agent = DeepAgent(AgentCard(name="timeout-integration", description="test"))
    agent.configure(
        DeepAgentConfig(
            enable_task_loop=True,
            completion_timeout=0.01,
        )
    )
    fake = FakeReactAgent(agent.card)
    fake.sleep_seconds = 1.0
    agent.set_react_agent(fake, initialized=True)
    original_invoke = fake.invoke
    observed_keys: list[tuple[str, str]] = []

    async def invoke_with_window(inputs: Any, session: Session, **kwargs: Any) -> dict[str, Any]:
        execution = current_trajectory_execution()
        assert execution is not None
        observed_keys.append(execution.key)
        assert advance_context_window(
            session_id=execution.session_id,
            subject_id=execution.subject_id,
            window_id="timed-out-window",
            messages=[{"message_id": "user"}],
        ) is not None
        return await original_invoke(inputs, session, **kwargs)

    monkeypatch.setattr(fake, "invoke", invoke_with_window)

    try:
        await agent.start()
        stream = await agent.attach_output()
        assert stream is not None

        await agent.send_input(
            SendInputRequest(
                request_id="timeout-integration",
                inputs={"query": "slow round"},
            )
        )
        chunks = [chunk async for chunk in stream]

        answers = [chunk.payload for chunk in chunks if getattr(chunk, "type", None) == "answer"]
        assert answers == [
            {
                "output": "Task loop round timed out after 0.01 seconds.",
                "result_type": "error",
            }
        ]
        assert fake.cancelled_count == 1
        assert len(observed_keys) == 1
        session_id, subject_id = observed_keys[0]
        assert current_context_window_messages(session_id=session_id, subject_id=subject_id) is None
    finally:
        await agent.stop()
        await Runner.stop()


@pytest.mark.asyncio
async def test_timed_out_round_closes_observability_spans_before_trace_flush() -> None:
    """A cancelled model call must end with its round, before run finalization."""
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from openjiuwen.core.single_agent.rail.base import AgentCallbackEvent
    from openjiuwen.extensions.observability import span_context
    from openjiuwen.extensions.observability.callback_handler import OtelCallbackHandler
    from openjiuwen.extensions.observability.config import ObservabilityConfig
    from openjiuwen.extensions.observability.semconv import (
        GEN_AI_CONVERSATION_ID,
        OJ_SPAN_FORCED_CLOSE_REASON,
        OJ_TRACE_ROOT,
    )
    from openjiuwen.harness.observability.rail import AgentObservabilityRail

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracker = span_context.ActiveSpanTracker()
    provider.add_span_processor(tracker)
    span_context.set_active_span_tracker(tracker)
    tracer = provider.get_tracer("timeout-observability-test")
    span_context.reset_state()
    root = tracer.start_span("run.root")
    root.set_attribute(OJ_TRACE_ROOT, True)
    root.set_attribute(GEN_AI_CONVERSATION_ID, "timeout-observability")
    span_context.set_root_span(root)
    handler = OtelCallbackHandler(ObservabilityConfig(enabled=True), tracer=tracer)

    class WaitingModel(FakeReactAgent):
        async def invoke(self, inputs, session, **kwargs):
            request = handler._open_llm_span({"messages": [], "model": "fake"})
            assert request is not None
            self.invoke_running.set()
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                self.cancelled_count += 1
                raise
            finally:
                self.invoke_running.clear()

    await Runner.start()
    agent = DeepAgent(AgentCard(name="timeout-observability", description="test"))
    agent.configure(DeepAgentConfig(enable_task_loop=True, completion_timeout=0.05))
    fake = WaitingModel(agent.card)
    agent.set_react_agent(fake, initialized=True)

    class TestObservabilityRail(AgentObservabilityRail):
        async def before_task_iteration(self, ctx):
            span_context.set_root_span(root)
            await super().before_task_iteration(ctx)

    observer = TestObservabilityRail(tracer=tracer)

    try:
        await agent.start()
        await agent.register_rail(observer)
        assert agent.agent_callback_manager.has_hooks(AgentCallbackEvent.BEFORE_TASK_ITERATION)
        stream = await agent.attach_output()
        assert stream is not None
        await agent.send_input(SendInputRequest(
            request_id="timeout-observability",
            inputs={"query": "wait for cancellation"},
        ))
        chunks = [chunk async for chunk in stream]
        assert any(getattr(chunk, "type", None) == "answer" for chunk in chunks)
        assert fake.cancelled_count == 1

        finished = exporter.get_finished_spans()
        rounds = [span for span in finished if ".task_iteration." in span.name]
        models = [span for span in finished if span.name == "chat fake"]
        assert len(rounds) == 1
        assert len(models) == 1
        assert root.is_recording()
        assert span_context.flush_child_spans(trace_id=root.context.trace_id) == 0
        assert all(
            span.attributes.get(OJ_SPAN_FORCED_CLOSE_REASON) != "trace_safety_flush"
            for span in (*rounds, *models)
        )
    finally:
        await agent.stop()
        root.end()
        await Runner.stop()
        provider.shutdown()
        span_context.reset_state()
        span_context.set_active_span_tracker(None)


def test_interaction_reclaims_a_stale_token_without_taking_another_owners_window() -> None:
    agent = DeepAgent(AgentCard(name="trajectory-owner", description="test"))
    session = MagicMock(spec=Session)
    session.get_session_id.return_value = "trajectory-owner"
    first = agent._ensure_interaction_trajectory_execution(session)
    assert first is not None
    key = {"session_id": first.session_id, "subject_id": first.subject_id}
    try:
        with agent._direct_trajectory_execution(session):
            assert next_trajectory_subject_position(**key) is None
        assert is_trajectory_execution_active(first)

        other = begin_trajectory_execution(*first.key)
        try:
            contender = agent._ensure_interaction_trajectory_execution(session)
            assert contender is None
            assert is_trajectory_execution_active(other)
        finally:
            finish_trajectory_execution(other)

        refreshed = agent._ensure_interaction_trajectory_execution(session)
        assert refreshed is not None and refreshed != first
        assert is_trajectory_execution_active(refreshed)
    finally:
        agent._finish_interaction_trajectory_execution(agent._interaction_trajectory_execution)


def test_replaced_retained_window_releases_after_its_producer_exits() -> None:
    agent = DeepAgent(AgentCard(name="retained-window", description="test"))
    toolkit = SessionToolkit()
    toolkit.upsert_running("spawn", "child", "Pending spawn")
    agent.set_session_toolkit(toolkit)
    old_session = MagicMock(spec=Session)
    old_session.get_session_id.return_value = "retained-window-old"
    new_session = MagicMock(spec=Session)
    new_session.get_session_id.return_value = "retained-window-new"

    old = None
    new = None
    try:
        with agent._direct_trajectory_execution(old_session):
            old = current_trajectory_execution()
            assert old is not None
            old_key = {"session_id": old.session_id, "subject_id": old.subject_id}
            assert advance_context_window(**old_key, window_id="old", messages=[{"message_id": "old"}])
        assert agent._retained_trajectory_execution == old

        with trajectory_producer(old):
            with agent._direct_trajectory_execution(new_session):
                new = current_trajectory_execution()
                assert new is not None
                new_key = {"session_id": new.session_id, "subject_id": new.subject_id}
                assert advance_context_window(**new_key, window_id="new", messages=[{"message_id": "new"}])
            assert agent._retained_trajectory_execution == new
            assert not is_trajectory_execution_active(old)
            assert current_context_window_messages(**old_key)
            assert next_trajectory_subject_position(**old_key)

        assert current_context_window_messages(**old_key) is None
        assert is_trajectory_execution_active(new)
        assert current_context_window_messages(**new_key)
    finally:
        agent._finish_retained_trajectory_execution(old)
        agent._finish_retained_trajectory_execution(new)
