# coding: utf-8
"""Tests for TeamAgent coordination lifecycle wiring."""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from typing import (
    Any,
    AsyncIterator,
)
from unittest.mock import (
    AsyncMock,
    MagicMock,
)

import pytest

from openjiuwen.agent_teams.agent.coordination.event_bus import (
    InnerEventMessage,
    InnerEventType,
)
from openjiuwen.agent_teams.agent.coordination.handlers.agent_lifecycle import (
    AgentLifecycleHandler,
)
from openjiuwen.agent_teams.agent.coordination.handlers.message import MessageHandler
from openjiuwen.agent_teams.agent.coordination.handlers.member import MemberHandler
from openjiuwen.agent_teams.agent.infra import TeamInfra
from openjiuwen.agent_teams.debate import DebateMessageRole, DebateRunState
from openjiuwen.agent_teams.agent.team_agent import (
    TeamAgent,
)
from openjiuwen.agent_teams.external.runtime import CliRuntimeBase
from openjiuwen.agent_teams.harness.state import HarnessState
from openjiuwen.agent_teams.team_context import TeamContextTracker
from openjiuwen.agent_teams.schema.blueprint import (
    DeepAgentSpec,
    LeaderSpec,
    TeamAgentSpec,
)
from openjiuwen.agent_teams.schema.events import (
    BroadcastEvent,
    EventMessage,
    MemberCanceledEvent,
    MemberExecutionChangedEvent,
    MemberShutdownEvent,
    MemberSpawnedEvent,
    MemberStatusChangedEvent,
    MessageEvent,
    TaskCancelledEvent,
    TaskClaimedEvent,
    TaskRevokedEvent,
    TaskRevisionRequestedEvent,
    TaskCompletedEvent,
    TaskCreatedEvent,
    TaskListDrainedEvent,
    TaskReleasedEvent,
    TaskSubmittedForReviewEvent,
    TaskUnblockedEvent,
    TaskUpdatedEvent,
    TaskVerifiedEvent,
    TeamCleanedEvent,
    TeamCompletedEvent,
    TeamEvent,
    ToolApprovalResultEvent,
)
from openjiuwen.agent_teams.schema.status import ExecutionStatus, MemberStatus
from openjiuwen.agent_teams.message_template import ExpandedMessage
from openjiuwen.agent_teams.schema.team import (
    MemberRosterEntry,
    TeamCompletionSnapshot,
    TeamMemberSpec,
    TeamRole,
    TeamRuntimeContext,
    TeamSpec,
)
from openjiuwen.agent_teams.tools.database import DatabaseConfig
from openjiuwen.core.session.interaction.interactive_input import InteractiveInput
from openjiuwen.core.single_agent.schema.agent_card import (
    AgentCard,
)


def _make_leader(
    lifecycle: str = "temporary",
    *,
    team_name: str = "test-team",
    member_name: str = "leader-1",
) -> TeamAgent:
    team_spec = TeamSpec(
        team_name=team_name,
        display_name=team_name,
        leader_member_name=member_name,
    )

    spec = TeamAgentSpec(
        agents={"leader": DeepAgentSpec()},
        team_name=team_name,
        lifecycle=lifecycle,
        leader=LeaderSpec(
            member_name=member_name,
            display_name="Leader",
            desc="PM",
        ),
    )
    context = TeamRuntimeContext(
        role=TeamRole.LEADER,
        member_name=member_name,
        desc="PM",
        team_spec=team_spec,
        db_config=DatabaseConfig(db_type="memory"),
    )
    agent = TeamAgent(
        AgentCard(
            id="t1",
            name="leader",
            description="test",
        ),
    )
    agent.configure(spec, context)
    return agent


async def _prepare_backend_db(agent: TeamAgent) -> None:
    """Initialize the leader's in-memory db and seed its team row.

    ``_make_leader`` builds the agent without initializing storage. Tests that
    call ``spawn_member`` directly (instead of driving the coordination
    start-up path that would init the db) must initialize it and create the
    ``team_info`` row first, so the member insert satisfies the foreign key.
    """
    backend = agent.team_backend
    await backend.db.initialize()
    await backend.db.team.create_team(
        team_name=backend.team_name,
        display_name=backend.team_name,
        leader_member_name=backend.member_name,
    )


async def _seed_shutdown_requested(agent: TeamAgent, member_name: str) -> None:
    """Seed the member row exactly as ``shutdown_member`` leaves it.

    ``TeamBackend.shutdown_member`` writes SHUTDOWN_REQUESTED *before* it sends
    the shutdown notice and publishes MEMBER_SHUTDOWN, and the teardown gate
    reads that status from the DB rather than from the event. Dispatching the
    event without the status behind it would exercise nothing.
    """
    backend = agent.team_backend
    await _prepare_backend_db(agent)
    await backend.spawn_member(
        member_name=member_name,
        display_name=member_name,
        agent_card=AgentCard(),
        desc="user avatar",
        status=MemberStatus.READY,
        role=TeamRole.HUMAN_AGENT,
    )
    await backend.db.member.update_member_status(
        member_name,
        backend.team_name,
        MemberStatus.SHUTDOWN_REQUESTED.value,
    )


def _make_human_agent(member_name: str = "human_alice") -> TeamAgent:
    """Build a configured ``role=HUMAN_AGENT`` avatar runtime.

    Mirrors ``_make_leader`` but with a HITT-enabled spec and a
    HUMAN_AGENT runtime context, so dispatcher role-aware filtering can
    be exercised directly.
    """
    team_spec = TeamSpec(
        team_name="hitt-team",
        display_name="hitt-team",
        leader_member_name="leader-1",
    )
    spec = TeamAgentSpec(
        agents={"leader": DeepAgentSpec()},
        team_name="hitt-team",
        lifecycle="temporary",
        enable_hitt=True,
        predefined_members=[
            TeamMemberSpec(
                member_name=member_name,
                display_name="Alice",
                role_type=TeamRole.HUMAN_AGENT,
                desc="user avatar",
            ),
        ],
    )
    context = TeamRuntimeContext(
        role=TeamRole.HUMAN_AGENT,
        member_name=member_name,
        desc="user avatar",
        team_spec=team_spec,
        db_config=DatabaseConfig(db_type="memory"),
    )
    agent = TeamAgent(
        AgentCard(
            id=member_name,
            name=member_name,
            description="avatar",
        ),
    )
    agent.configure(spec, context)
    return agent


@pytest.mark.asyncio
@pytest.mark.level0
async def test_interact_on_unstarted_avatar_enqueues_user_input():
    """Driving a spawned-but-unstarted avatar enqueues USER_INPUT safely.

    Regression: the ``$<name>`` drive used to call ``deliver_input`` →
    ``harness.send`` directly from the leader's coroutine. When the avatar
    was spawned but its run cycle had not yet started its harness (e.g. the
    leader's initial routed input), that raised "NativeHarness not started".
    Routing the drive through the avatar's own coordination (``interact`` →
    USER_INPUT) must not touch the harness — it only enqueues, and the
    avatar's loop consumes it after ``coordination.start`` starts the harness.
    """
    agent = _make_human_agent("human_alice")
    bus = agent.coordination_loop
    # Configured but coordination never started → harness not started.
    assert bus is not None
    assert bus.is_running is False

    # Must not raise (the old reach-in raised on the unstarted harness).
    await agent.interact("please summarise design.md")

    queued = await asyncio.wait_for(bus._event_queue.get(), timeout=1.0)
    assert queued.event_type == InnerEventType.USER_INPUT
    assert queued.payload["content"] == "please summarise design.md"


@pytest.mark.level0
def test_coordination_loop_created_on_configure():
    """configure() creates a EventBus."""
    agent = _make_leader()
    assert agent.coordination_loop is not None
    assert agent.coordination_loop.role == TeamRole.LEADER


@pytest.mark.asyncio
@pytest.mark.level0
async def test_start_stop_coordination():
    """_start/_stop manage the loop lifecycle."""
    agent = _make_leader()
    await agent._start_coordination(session=None)
    assert agent.coordination_loop.is_running is True
    await agent._stop_coordination()
    assert agent.coordination_loop.is_running is False


@pytest.mark.asyncio
@pytest.mark.level0
async def test_wake_feeds_messages_to_agent():
    """When loop wakes, unread messages are fed
    to the DeepAgent via follow_up or Runner."""
    agent = _make_leader()
    fake_msg = MagicMock()
    fake_msg.message_id = "msg-1"
    fake_msg.from_member_name = "dev-1"
    fake_msg.content = "task done"
    fake_msg.broadcast = False
    fake_msg.timestamp = 1000
    agent._configurator.message_manager = MagicMock()
    agent._configurator.message_manager.mark_message_read = AsyncMock(return_value=True)
    agent._coordination.dispatcher.message._read_all_unread = AsyncMock(
        side_effect=[[fake_msg], []],
    )
    agent._is_agent_running = lambda: False
    # The message handler feeds unread messages to the runtime via deliver_input.
    agent.deliver_input = AsyncMock()

    await agent._start_coordination(session=None)

    event = EventMessage.from_event(
        MessageEvent(
            team_name="test-team",
            message_id="msg-1",
            from_member_name="dev-1",
            to_member_name="leader-1",
        )
    )
    await agent.coordination_loop.enqueue(event)
    await asyncio.sleep(0.1)

    await agent._stop_coordination()
    agent.deliver_input.assert_called_once()


def _debate_message(
    message_id: str,
    sender: str,
    *,
    round_id: str,
    role: str,
    content: str,
) -> SimpleNamespace:
    return SimpleNamespace(
        message_id=message_id,
        from_member_name=sender,
        to_member_name="leader-1",
        content=content,
        broadcast=False,
        timestamp=1000,
        protocol="plain",
        meta=None,
        coordination_meta=json.dumps(
            {
                "kind": "team_debate",
                "round_id": round_id,
                "message_role": role,
            }
        ),
    )


@pytest.mark.asyncio
@pytest.mark.level0
async def test_capped_teammate_auto_answers_peer_before_interrupt_deferral() -> None:
    state, host, _, infra, handler = _debate_message_handler(TeamRole.TEAMMATE)
    await state.activate_participant("round-1")
    await state.mark_participant_capped("round-1")
    host.has_pending_interrupt.return_value = True
    infra.message_manager.send_message = AsyncMock(return_value="notice-1")
    infra.team_backend.get_member.side_effect = lambda member_name: SimpleNamespace(
        member_name=member_name,
        display_name="Data Analyst" if member_name == "dev-1" else "Logic Master",
        role=TeamRole.TEAMMATE.value,
    )
    peer = _debate_message(
        "peer-1",
        "analyst",
        round_id="round-1",
        role="peer",
        content="Can you respond?",
    )
    handler._read_all_unread = AsyncMock(side_effect=[[peer], []])

    await handler._process_unread_messages("dev-1")

    host.deliver_input.assert_not_awaited()
    infra.message_manager.send_message.assert_awaited_once()
    call = infra.message_manager.send_message.await_args
    assert call.kwargs["to_member_name"] == "analyst"
    assert call.kwargs["from_member_name"] == "dev-1"
    assert "Data Analyst has reached" in call.kwargs["content"]
    assert call.kwargs["options"].coordination_meta["message_role"] == "cap_notice"
    infra.message_manager.mark_messages_read.assert_awaited_once_with([peer], "dev-1")


@pytest.mark.asyncio
@pytest.mark.level0
async def test_failed_cap_notice_leaves_peer_message_unread() -> None:
    state, host, _, infra, handler = _debate_message_handler(TeamRole.TEAMMATE)
    await state.activate_participant("round-1")
    await state.mark_participant_capped("round-1")
    infra.message_manager.send_message = AsyncMock(return_value=None)
    peer = _debate_message(
        "peer-1",
        "analyst",
        round_id="round-1",
        role="peer",
        content="Can you respond?",
    )
    handler._read_all_unread = AsyncMock(side_effect=[[peer], []])

    await handler._process_unread_messages("dev-1")

    host.deliver_input.assert_not_awaited()
    infra.message_manager.mark_messages_read.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_capped_teammate_does_not_auto_answer_non_teammate_sender() -> None:
    state, host, _, infra, handler = _debate_message_handler(TeamRole.TEAMMATE)
    await state.activate_participant("round-1")
    await state.mark_participant_capped("round-1")
    infra.team_backend.get_member.return_value = SimpleNamespace(
        role=TeamRole.LEADER.value,
    )
    message = _debate_message(
        "peer-1",
        "leader-1",
        round_id="round-1",
        role="peer",
        content="Can you respond?",
    )
    handler._read_all_unread = AsyncMock(side_effect=[[message], []])
    handler._expand = AsyncMock(
        return_value=ExpandedMessage(body=message.content, is_template=False),
    )

    await handler._process_unread_messages("dev-1")

    host.deliver_input.assert_awaited_once()
    infra.message_manager.send_message.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.level0
@pytest.mark.parametrize(
    ("role", "round_id"),
    [
        (DebateMessageRole.CAP_NOTICE.value, "round-1"),
        (DebateMessageRole.PEER.value, "round-2"),
        (None, "round-1"),
    ],
)
async def test_non_intercepted_debate_messages_reach_model_without_cap_reply_hint(
    role: str | None,
    round_id: str,
) -> None:
    state, host, _, infra, handler = _debate_message_handler(TeamRole.TEAMMATE)
    await state.activate_participant("round-1")
    await state.mark_participant_capped("round-1")
    message = _debate_message(
        "message-1",
        "analyst",
        round_id=round_id,
        role=role or "unknown",
        content="Member analyst has reached the debate limit and cannot reply.",
    )
    if role is None:
        message.coordination_meta = None
    handler._read_all_unread = AsyncMock(side_effect=[[message], []])
    handler._expand = AsyncMock(
        return_value=ExpandedMessage(body=message.content, is_template=False),
    )

    await handler._process_unread_messages("dev-1")

    host.deliver_input.assert_awaited_once()
    text = host.deliver_input.await_args.args[0]
    if role == DebateMessageRole.CAP_NOTICE.value:
        assert 'kind="reply-hint"' not in text
    else:
        assert 'kind="reply-hint"' in text
    infra.message_manager.send_message.assert_not_awaited()


async def _dispatch(agent: TeamAgent, event: EventMessage) -> None:
    """Activate the configured runtime boundary before dispatching an event."""
    dispatcher = agent._coordination.dispatcher
    await dispatcher.activate_and_flush()
    await dispatcher.dispatch(event)


def _debate_message_handler(
    role: TeamRole,
) -> tuple[DebateRunState, SimpleNamespace, SimpleNamespace, TeamInfra, MessageHandler]:
    state = DebateRunState(language="en")
    backend = SimpleNamespace(
        debate_state=state,
        get_member_status=AsyncMock(return_value=MemberStatus.READY.value),
        get_member=AsyncMock(
            return_value=SimpleNamespace(role=TeamRole.TEAMMATE.value),
        ),
        is_human_agent=AsyncMock(return_value=False),
    )
    manager = MagicMock()
    manager.send_message = AsyncMock(return_value="message-1")
    manager.mark_messages_read = AsyncMock(return_value=1)
    infra = TeamInfra(team_backend=backend, message_manager=manager)
    host = SimpleNamespace(
        deliver_input=AsyncMock(),
        has_pending_interrupt=MagicMock(return_value=False),
    )
    blueprint = SimpleNamespace(
        role=role,
        member_name="leader-1" if role == TeamRole.LEADER else "dev-1",
        team_spec=SimpleNamespace(language="en"),
    )
    handler = MessageHandler(host, blueprint, infra, SimpleNamespace())
    return state, host, blueprint, infra, handler


@pytest.mark.asyncio
@pytest.mark.level0
async def test_tagged_invite_activates_teammate_debate_round() -> None:
    state, host, _, infra, handler = _debate_message_handler(TeamRole.TEAMMATE)
    handler._expand = AsyncMock(
        return_value=ExpandedMessage(body="Please join the debate.", is_template=False),
    )
    handler._read_all_unread = AsyncMock(
        side_effect=[
            [
                _debate_message(
                    "invite-1",
                    "leader-1",
                    round_id="round-1",
                    role="invite",
                    content="Please join the debate.",
                )
            ],
            [],
        ]
    )

    await handler._process_unread_messages("dev-1")

    assert state.participant_round_id == "round-1"
    host.deliver_input.assert_awaited_once()
    infra.message_manager.mark_messages_read.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_leader_captures_final_reports_and_wakes_once_after_all_arrive() -> None:
    state, host, _, infra, handler = _debate_message_handler(TeamRole.LEADER)
    round_id = await state.begin_round(
        {"call-a": {"member-a"}, "call-b": {"member-b"}},
    )
    await state.settle_invitation("call-a", succeeded=True)
    await state.settle_invitation("call-b", succeeded=True)

    for message in (
        _debate_message(
            "report-a",
            "member-a",
            round_id=round_id,
            role="final_report",
            content="Report A",
        ),
        _debate_message(
            "report-b",
            "member-b",
            round_id=round_id,
            role="final_report",
            content="Report B",
        ),
        _debate_message(
            "report-a-duplicate",
            "member-a",
            round_id=round_id,
            role="final_report",
            content="Duplicate A",
        ),
    ):
        handler._read_all_unread = AsyncMock(side_effect=[[message], []])
        await handler._process_unread_messages("leader-1")

    host.deliver_input.assert_awaited_once()
    assert host.deliver_input.await_args.kwargs["use_steer"] is True
    prompt = host.deliver_input.await_args.args[0]
    assert "Report A" in prompt
    assert "Report B" in prompt
    assert "Duplicate A" not in prompt
    assert infra.message_manager.mark_messages_read.await_count == 3


@pytest.mark.asyncio
@pytest.mark.level0
async def test_leader_defers_final_report_while_interrupt_is_pending() -> None:
    state, host, _, infra, handler = _debate_message_handler(TeamRole.LEADER)
    round_id = await state.begin_round({"call-a": {"member-a"}})
    await state.settle_invitation("call-a", succeeded=True)
    report = _debate_message(
        "report-a",
        "member-a",
        round_id=round_id,
        role="final_report",
        content="Report A",
    )
    host.has_pending_interrupt.return_value = True
    handler._read_all_unread = AsyncMock(side_effect=[[report], []])

    await handler._process_unread_messages("leader-1")

    assert state.reports == {}
    host.deliver_input.assert_not_awaited()
    infra.message_manager.mark_messages_read.assert_not_awaited()

    host.has_pending_interrupt.return_value = False
    handler._read_all_unread = AsyncMock(side_effect=[[report], []])
    await handler._process_unread_messages("leader-1")

    assert state.reports == {"member-a": "Report A"}
    host.deliver_input.assert_awaited_once()
    infra.message_manager.mark_messages_read.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_mailbox_poll_retries_finalization_after_failure_event_wakeup_error() -> None:
    state, host, _, _, handler = _debate_message_handler(TeamRole.LEADER)
    host.deliver_input.side_effect = [RuntimeError("temporarily unavailable"), None]
    await state.begin_round({"call-a": {"member-a"}})
    await state.settle_invitation("call-a", succeeded=True)

    with pytest.raises(RuntimeError, match="temporarily unavailable"):
        await state.mark_failed("member-a")

    handler._read_all_unread = AsyncMock(return_value=[])
    await handler._process_unread_messages("leader-1")

    assert state.finalized is True
    assert host.deliver_input.await_count == 2


@pytest.mark.asyncio
@pytest.mark.level0
async def test_failure_event_defers_debate_wakeup_until_interrupt_clears() -> None:
    state, host, blueprint, infra, message_handler = _debate_message_handler(
        TeamRole.LEADER,
    )
    member_handler = MemberHandler(host, blueprint, infra, SimpleNamespace())
    await state.begin_round({"call-a": {"member-a"}})
    await state.settle_invitation("call-a", succeeded=True)
    host.has_pending_interrupt.return_value = True

    event = EventMessage.from_event(
        MemberStatusChangedEvent(
            team_name="test-team",
            member_name="member-a",
            old_status=MemberStatus.BUSY.value,
            new_status=MemberStatus.ERROR.value,
        )
    )
    await member_handler.on_member_event(event)

    assert state.failed_participants == {"member-a"}
    assert state.finalizing is False
    assert state.finalized is False
    host.deliver_input.assert_not_awaited()

    host.has_pending_interrupt.return_value = False
    message_handler._read_all_unread = AsyncMock(return_value=[])
    await message_handler._process_unread_messages("leader-1")

    assert state.finalized is True
    host.deliver_input.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_external_user_input_resets_a_finalized_leader_debate() -> None:
    state, host, blueprint, infra, _ = _debate_message_handler(TeamRole.LEADER)
    state.round_id = "completed-round"
    state.finalized = True
    handler = AgentLifecycleHandler(host, blueprint, infra, SimpleNamespace())

    await handler.on_user_input(
        InnerEventMessage(
            event_type=InnerEventType.USER_INPUT,
            payload={"content": "start another debate"},
        )
    )

    assert state.round_id is None
    assert state.finalized is False
    host.deliver_input.assert_awaited_once_with("start another debate")


@pytest.mark.asyncio
@pytest.mark.level0
@pytest.mark.parametrize("terminal_kind", ["member_error", "execution_failed"])
async def test_leader_treats_explicit_member_failure_as_debate_terminal(
    terminal_kind: str,
) -> None:
    state, host, blueprint, infra, _ = _debate_message_handler(TeamRole.LEADER)
    handler = MemberHandler(host, blueprint, infra, SimpleNamespace())
    await state.begin_round({"call-a": {"member-a"}})
    await state.settle_invitation("call-a", succeeded=True)
    if terminal_kind == "member_error":
        event = EventMessage.from_event(
            MemberStatusChangedEvent(
                team_name="test-team",
                member_name="member-a",
                old_status=MemberStatus.BUSY.value,
                new_status=MemberStatus.ERROR.value,
            )
        )
    else:
        event = EventMessage.from_event(
            MemberExecutionChangedEvent(
                team_name="test-team",
                member_name="member-a",
                old_status=ExecutionStatus.RUNNING.value,
                new_status=ExecutionStatus.FAILED.value,
            )
        )

    await handler.on_member_event(event)

    host.deliver_input.assert_awaited_once()
    assert "member-a" in host.deliver_input.await_args.args[0]


def _make_teammate() -> TeamAgent:
    team_spec = TeamSpec(
        team_name="test-team",
        display_name="test-team",
        leader_member_name="leader-1",
    )
    spec = TeamAgentSpec(
        agents={"leader": DeepAgentSpec()},
        team_name="test-team",
    )
    ctx = TeamRuntimeContext(
        role=TeamRole.TEAMMATE,
        member_name="dev-1",
        desc="dev",
        team_spec=team_spec,
        db_config=DatabaseConfig(db_type="memory"),
    )
    agent = TeamAgent(AgentCard(id="dev-1", name="dev", description="test"))
    agent.configure(spec, ctx)
    return agent


async def _leader_with_human(agent: TeamAgent, member_name: str, status: MemberStatus) -> list:
    """Seed a human member at ``status``, register its controller callback.

    Returns the list the callback appends to.
    """
    await _prepare_backend_db(agent)
    backend = agent.team_backend
    await backend.spawn_member(
        member_name=member_name,
        display_name=member_name,
        agent_card=AgentCard(),
        desc="user avatar",
        status=MemberStatus.READY,
        role=TeamRole.HUMAN_AGENT,
    )
    if status is not MemberStatus.READY:
        await backend.db.member.update_member_status(member_name, backend.team_name, status.value)

    received: list = []

    async def cb(evt):
        received.append(evt)

    await backend.register_human_agent_inbound(member_name, cb)

    fake_row = MagicMock()
    fake_row.content = "team traffic"
    fake_row.timestamp = 12345
    fake_row.meta = None
    agent._configurator.message_manager = MagicMock()
    agent._configurator.message_manager.db.message.get_message = AsyncMock(return_value=fake_row)
    return received


@pytest.mark.asyncio
@pytest.mark.level0
async def test_human_inbound_still_fires_while_shutdown_requested():
    """A human on its way out must still be delivered to.

    ``shutdown_member`` flips the status to SHUTDOWN_REQUESTED *before* it sends
    the shutdown notice. Cutting delivery at the request would drop the one
    message that tells this person's controller they were removed from the team.
    """
    agent = _make_leader()
    received = await _leader_with_human(agent, "human_alice", MemberStatus.SHUTDOWN_REQUESTED)

    await agent._coordination.dispatcher.message._notify_human_agent_inbound(
        EventMessage.from_event(
            MessageEvent(
                team_name="test-team",
                message_id="msg-1",
                from_member_name="leader-1",
                to_member_name="human_alice",
            )
        )
    )

    assert len(received) == 1


@pytest.mark.asyncio
@pytest.mark.level0
async def test_human_inbound_stops_once_member_is_shutdown():
    """A human that has left the team stops receiving the team's traffic."""
    agent = _make_leader()
    received = await _leader_with_human(agent, "human_alice", MemberStatus.SHUTDOWN)

    await agent._coordination.dispatcher.message._notify_human_agent_inbound(
        EventMessage.from_event(
            MessageEvent(
                team_name="test-team",
                message_id="msg-1",
                from_member_name="leader-1",
                to_member_name="human_alice",
            )
        )
    )

    assert received == []


@pytest.mark.asyncio
@pytest.mark.level0
async def test_broadcast_skips_departed_human_but_reaches_the_live_one():
    """Broadcast fan-out is keyed on reachability, not on the human role."""
    agent = _make_leader()
    gone = await _leader_with_human(agent, "human_gone", MemberStatus.SHUTDOWN)
    still_here = await _leader_with_human(agent, "human_here", MemberStatus.READY)

    await agent._coordination.dispatcher.message._notify_human_agent_inbound(
        EventMessage.from_event(
            BroadcastEvent(
                team_name="test-team",
                message_id="msg-1",
                from_member_name="leader-1",
            )
        )
    )

    assert gone == []
    assert len(still_here) == 1


@pytest.mark.asyncio
@pytest.mark.level0
async def test_human_agent_inbound_callback_fires_on_message_event():
    """Leader-side dispatcher must forward team→human_agent messages
    to the registered ``on_inbound`` callback so the SDK can deliver
    them to the external user."""
    agent = _make_leader()

    # Register a human-agent member name on the live backend so
    # ``is_human_agent`` recognises the recipient. Persist to DB
    # so async queries find the row.
    await _prepare_backend_db(agent)
    await agent.team_backend.spawn_member(
        member_name="human_alice",
        display_name="Alice",
        agent_card=AgentCard(),
        desc="user avatar",
        role=TeamRole.HUMAN_AGENT,
    )

    received: list = []

    async def cb(evt):
        received.append(evt)

    await agent.team_backend.register_human_agent_inbound("human_alice", cb)

    # Mock the message DB lookup the dispatcher does to fetch the body.
    fake_row = MagicMock()
    fake_row.content = "leader pinging the user"
    fake_row.timestamp = 12345
    agent._configurator.message_manager = MagicMock()
    agent._configurator.message_manager.db.message.get_message = AsyncMock(return_value=fake_row)

    await agent._start_coordination(session=None)

    event = EventMessage.from_event(
        MessageEvent(
            team_name="test-team",
            message_id="msg-99",
            from_member_name="dev-1",
            to_member_name="human_alice",
        )
    )
    await agent.coordination_loop.enqueue(event)
    await asyncio.sleep(0.1)
    await agent._stop_coordination()

    assert len(received) == 1
    evt = received[0]
    assert evt.member_name == "human_alice"
    assert evt.sender == "dev-1"
    assert evt.body == "leader pinging the user"
    assert evt.broadcast is False
    assert evt.message_id == "msg-99"


@pytest.mark.asyncio
@pytest.mark.level0
@pytest.mark.parametrize("system_denial", [False, True])
async def test_tool_approval_event_resumes_interrupt(system_denial):
    """Tool approval result event should resume teammate HITL with InteractiveInput."""
    team_spec = TeamSpec(
        team_name="test-team",
        display_name="test-team",
        leader_member_name="leader-1",
    )
    spec = TeamAgentSpec(agents={"leader": DeepAgentSpec()}, team_name="test-team")
    ctx = TeamRuntimeContext(
        role=TeamRole.TEAMMATE,
        member_name="dev-1",
        desc="dev",
        team_spec=team_spec,
    )
    agent = TeamAgent(AgentCard(id="dev-1", name="dev", description="test"))
    agent.configure(spec, ctx)
    agent.resume_interrupt = AsyncMock()

    event = EventMessage.from_event(
        ToolApprovalResultEvent(
            team_name="test-team",
            member_name="dev-1",
            tool_call_id="call-1",
            approved=not system_denial,
            feedback="ok" if not system_denial else "timeout",
            auto_confirm=not system_denial,
            system_denial=system_denial,
        )
    )
    await _dispatch(agent, event)

    agent.resume_interrupt.assert_awaited_once()
    interactive_input = agent.resume_interrupt.await_args.args[0]
    answer = interactive_input.user_inputs["call-1"]
    assert answer["approved"] is (not system_denial)
    assert answer["feedback"] == ("timeout" if system_denial else "ok")
    assert answer["auto_confirm"] is (not system_denial)
    assert answer["system_denial"] is system_denial


@pytest.mark.level0
def test_build_approval_interactive_input_wraps_payload():
    from openjiuwen.agent_teams.harness.interrupt_resume import build_approval_interactive_input

    interactive_input = build_approval_interactive_input(
        "call-1",
        approved=True,
        feedback="ok",
        auto_confirm=True,
    )

    assert interactive_input is not None
    assert interactive_input.user_inputs["call-1"] == {
        "approved": True,
        "feedback": "ok",
        "auto_confirm": True,
        "system_denial": False,
    }


@pytest.mark.level0
@pytest.mark.parametrize("tool_call_id", [None, "", 1])
def test_build_approval_interactive_input_rejects_invalid_id(tool_call_id):
    from openjiuwen.agent_teams.harness.interrupt_resume import build_approval_interactive_input

    assert build_approval_interactive_input(tool_call_id, approved=True) is None


@pytest.mark.level0
def test_mailbox_approval_json_wraps_as_interactive_input():
    from openjiuwen.agent_teams.harness.interrupt_resume import build_approval_interactive_input

    handler = object.__new__(MessageHandler)
    msg = SimpleNamespace(
        protocol="json",
        content=json.dumps(
            {
                "type": "tool_approval_result",
                "tool_call_id": "call-1",
                "approved": True,
                "feedback": "ok",
                "auto_confirm": True,
            }
        ),
    )
    payload = handler._try_parse_approval_payload(msg)
    interactive_input = build_approval_interactive_input(
        payload.get("tool_call_id"),
        approved=payload.get("approved"),
        feedback=payload.get("feedback") or "",
        auto_confirm=bool(payload.get("auto_confirm", False)),
    )

    assert interactive_input is not None
    assert interactive_input.user_inputs["call-1"]["approved"] is True
    assert interactive_input.user_inputs["call-1"]["feedback"] == "ok"


@pytest.mark.level0
def test_mailbox_approval_json_null_id_is_not_resumable():
    from openjiuwen.agent_teams.harness.interrupt_resume import build_approval_interactive_input

    handler = object.__new__(MessageHandler)
    msg = SimpleNamespace(
        protocol="json",
        content=json.dumps(
            {
                "type": "tool_approval_result",
                "tool_call_id": None,
                "approved": True,
            }
        ),
    )
    payload = handler._try_parse_approval_payload(msg)
    assert payload is not None
    assert (
        build_approval_interactive_input(payload.get("tool_call_id"), approved=True) is None
    )


@pytest.mark.asyncio
@pytest.mark.level0
async def test_mailbox_scans_past_plain_to_admit_approval_under_interrupt():
    """Plain send_message ahead of approval json must not permanently stick ASK.

    Reproduces the timeout-deny miss: pending interrupt + verbal leader reply
    ahead of protocol=json tool_approval_result previously broke the drain
    before the approval could resume.
    """
    host = MagicMock()
    host.has_pending_interrupt = MagicMock(side_effect=[True, True, False])
    host.resume_interrupt = AsyncMock()
    host.deliver_input = AsyncMock()
    blueprint = MagicMock()
    blueprint.role = TeamRole.TEAMMATE
    blueprint.member_name = "worker-a"
    mm = MagicMock()
    mm.team_name = "team-t"
    mm.mark_message_read = AsyncMock()
    mm.mark_messages_read = AsyncMock()
    backend = MagicMock()
    backend.session_budget_state = None
    backend.debate_state = None
    backend.is_human_agent = AsyncMock(return_value=False)
    infra = MagicMock()
    infra.message_manager = mm
    infra.team_backend = backend
    handler = MessageHandler(host, blueprint, infra, SimpleNamespace())

    plain = SimpleNamespace(
        message_id="plain-1",
        protocol="plain",
        content="please wait",
        from_member_name="leader",
        broadcast=False,
        timestamp=1,
        coordination_meta=None,
    )
    approval = SimpleNamespace(
        message_id="approve-1",
        protocol="json",
        content=json.dumps(
            {
                "type": "tool_approval_result",
                "tool_call_id": "call-stuck",
                "approved": False,
                "feedback": "approval timed out; denied by system",
                "system_denial": True,
                "auto_confirm": False,
            }
        ),
        from_member_name="leader",
        broadcast=False,
        timestamp=2,
        coordination_meta=None,
    )
    handler._read_all_unread = AsyncMock(side_effect=[[plain, approval], []])
    handler._harness_input_blocked = AsyncMock(return_value=False)

    await handler._process_unread_messages("worker-a")

    host.resume_interrupt.assert_awaited_once()
    interactive = host.resume_interrupt.await_args.args[0]
    assert "call-stuck" in interactive.user_inputs
    assert interactive.user_inputs["call-stuck"]["approved"] is False
    assert interactive.user_inputs["call-stuck"]["system_denial"] is True
    host.deliver_input.assert_not_awaited()
    mm.mark_message_read.assert_any_await("approve-1", "worker-a")


def _interactive_input(tool_call_id: str) -> InteractiveInput:
    ii = InteractiveInput()
    ii.update(tool_call_id, {"approved": True, "feedback": "", "auto_confirm": False})
    return ii


def _wire_harness(agent: TeamAgent) -> MagicMock:
    harness = MagicMock()
    harness.send = AsyncMock()
    harness.state = HarnessState.IDLE
    agent._configurator.resources.harness = harness
    return harness


@pytest.mark.asyncio
@pytest.mark.level0
async def test_resume_interrupt_queues_when_round_busy():
    """A 2nd approval arriving while the round is busy is queued, not dropped."""
    agent = _make_leader()
    harness = _wire_harness(agent)
    sc = agent._stream_controller
    sc.is_valid_interrupt_resume = MagicMock(return_value=False)  # slot absent (round busy)
    sc.has_in_flight_round = MagicMock(return_value=True)

    status = await agent.resume_interrupt(_interactive_input("call-2"))

    assert status == "queued"
    harness.send.assert_not_called()
    assert sc._pending_interrupt_resumes  # the approval is buffered, not lost


@pytest.mark.asyncio
@pytest.mark.level0
async def test_queued_interrupt_drained_when_ask_committed():
    """A queued approval is delivered once the round commits its interrupt."""
    agent = _make_leader()
    harness = _wire_harness(agent)
    sc = agent._stream_controller
    sc.is_valid_interrupt_resume = MagicMock(return_value=False)
    sc.has_in_flight_round = MagicMock(return_value=True)

    approval = _interactive_input("call-2")
    await agent.resume_interrupt(approval)
    harness.send.assert_not_called()

    # Round settles and re-commits the 2nd tool's interrupt → approval now valid.
    sc.is_valid_interrupt_resume = MagicMock(return_value=True)
    await sc._drain_pending_interrupt_resumes()

    harness.send.assert_awaited_once_with(approval)
    assert sc._pending_interrupt_resumes == []


@pytest.mark.asyncio
@pytest.mark.level0
async def test_resume_interrupt_dropped_when_stale():
    """An approval with no pending interrupt and no in-flight round is dropped."""
    agent = _make_leader()
    harness = _wire_harness(agent)
    sc = agent._stream_controller
    sc.is_valid_interrupt_resume = MagicMock(return_value=False)
    sc.has_in_flight_round = MagicMock(return_value=False)

    status = await agent.resume_interrupt(_interactive_input("call-x"))

    assert status == "dropped"
    harness.send.assert_not_called()
    assert sc._pending_interrupt_resumes == []


@pytest.mark.asyncio
@pytest.mark.level0
async def test_concurrent_resume_interrupts_serialize_under_lock():
    """A delivered-branch send holds the lock; a concurrent approval cannot
    touch the queue until that send resolves.

    The lock's purpose is to serialize the delivered branch's ``harness.send``
    (run under the lock) against concurrent queue mutation. Make ``a``'s send
    block on an event so it parks while holding the lock; ``b`` must then be
    blocked out of the critical section — it cannot queue until ``a``'s send
    completes and the lock is released.
    """
    agent = _make_leader()
    harness = _wire_harness(agent)
    sc = agent._stream_controller

    a = _interactive_input("call-a")
    b = _interactive_input("call-b")
    parked = asyncio.Event()
    released = asyncio.Event()

    async def blocking_send(_content, **_kwargs):
        parked.set()
        await released.wait()

    harness.send = AsyncMock(side_effect=blocking_send)
    # ``a`` is valid → delivered branch (holds the lock during the send);
    # ``b`` is invalid → must queue (but only once it can acquire the lock).
    sc.is_valid_interrupt_resume = MagicMock(side_effect=lambda x: x is a)
    sc.has_in_flight_round = MagicMock(return_value=True)

    task_a = asyncio.create_task(agent.resume_interrupt(a))
    await asyncio.wait_for(parked.wait(), timeout=1.0)  # a is inside its send, holding the lock
    task_b = asyncio.create_task(agent.resume_interrupt(b))
    await asyncio.sleep(0)  # let b try (and fail) to acquire the lock
    assert sc._pending_interrupt_resumes == []  # b could not enter the critical section

    released.set()
    await asyncio.gather(task_a, task_b)

    assert a not in sc._pending_interrupt_resumes  # a was delivered, not queued
    assert b in sc._pending_interrupt_resumes


@pytest.mark.asyncio
@pytest.mark.level0
async def test_drain_delivers_only_one_when_multiple_valid():
    """The drain delivers at most ONE approval per pass even if several are valid.

    A delivery starts a resume round that clears the interrupt slot, so any
    later valid approvals become invalid until the round re-commits their ask.
    Draining them all in one pass would double-send against the same slot.
    """
    agent = _make_leader()
    harness = _wire_harness(agent)
    sc = agent._stream_controller
    sc.is_valid_interrupt_resume = MagicMock(return_value=True)

    first = _interactive_input("call-1")
    second = _interactive_input("call-2")
    sc._pending_interrupt_resumes.extend([first, second])

    await sc._drain_pending_interrupt_resumes()

    harness.send.assert_awaited_once()  # only the first valid one
    assert harness.send.await_args.args[0] is first
    assert sc._pending_interrupt_resumes == [second]  # the other stays queued


@pytest.mark.asyncio
@pytest.mark.level0
async def test_drain_drops_approval_when_send_fails():
    """A failed drain send drops the approval instead of re-queueing.

    Re-queueing + waiting for the next IDLE settle would stall forever: a send
    failure means the harness is unavailable, so no later IDLE settle fires to
    re-drain. Dropping avoids resurrecting the original watchdog-stall shape.
    """
    agent = _make_leader()
    harness = _wire_harness(agent)
    sc = agent._stream_controller
    sc.is_valid_interrupt_resume = MagicMock(return_value=True)

    approval = _interactive_input("call-1")
    sc._pending_interrupt_resumes.append(approval)
    harness.send = AsyncMock(side_effect=RuntimeError("harness gone"))

    await sc._drain_pending_interrupt_resumes()

    harness.send.assert_awaited_once_with(approval)
    assert sc._pending_interrupt_resumes == []  # dropped, not re-queued


@pytest.mark.asyncio
@pytest.mark.level0
async def test_idle_settle_schedules_deferred_drain_delivery():
    """_on_idle_settled drains a queued approval off the supervisor callback path.

    Reproduces the production trigger: a queued approval plus a committed
    pending interrupt schedules the drain as a task (not an inline harness.send
    that would deadlock the supervisor) and delivers it once the task runs.
    """
    agent = _make_leader()
    harness = _wire_harness(agent)
    sc = agent._stream_controller
    sc.is_valid_interrupt_resume = MagicMock(return_value=True)
    sc.has_pending_interrupt = MagicMock(return_value=True)

    approval = _interactive_input("call-2")
    sc._pending_interrupt_resumes.append(approval)
    sc._state.team_member = None  # skip the db-backed shutdown guard; drain is the unit under test

    await sc._on_idle_settled()
    # The drain was scheduled off the on_state callback path, NOT executed
    # inline: an inline harness.send here would deadlock the supervisor in
    # production (it awaits an ack the supervisor can only resolve after the
    # callback returns). Assert no send fired during _on_idle_settled itself,
    # and that a drain task was actually scheduled.
    assert sc._drain_task is not None
    harness.send.assert_not_called()
    await sc._drain_task

    harness.send.assert_awaited_once_with(approval)
    assert sc._pending_interrupt_resumes == []


@pytest.mark.asyncio
@pytest.mark.level0
async def test_idle_settle_drops_orphans_when_no_pending_interrupt():
    """A queued approval whose ask never re-committed is dropped at IDLE."""
    agent = _make_leader()
    harness = _wire_harness(agent)
    sc = agent._stream_controller
    sc.has_pending_interrupt = MagicMock(return_value=False)

    sc._pending_interrupt_resumes.append(_interactive_input("call-orphan"))
    sc._state.team_member = None  # skip the db-backed shutdown guard
    await sc._on_idle_settled()
    await sc._drain_task

    harness.send.assert_not_called()
    assert sc._pending_interrupt_resumes == []


@pytest.mark.asyncio
@pytest.mark.level0
async def test_idle_human_agent_tears_down_on_self_shutdown():
    """An idle member on its way out settles without a final round.

    Its harness has nothing running to ride, and waking it just to hand it a
    "you are being shut down" notice would burn an LLM round on a goodbye. The
    harness-input gate must therefore settle it straight to SHUTDOWN; otherwise
    the run cycle never ends and the member is stuck in SHUTDOWN_REQUESTED
    forever (notably blocking a temporary team's ``clean_team``).
    """
    agent = _make_human_agent("human_alice")
    await _seed_shutdown_requested(agent, "human_alice")
    agent.shutdown_self = AsyncMock()
    assert not agent.has_in_flight_round()

    event = EventMessage.from_event(
        MemberShutdownEvent(
            team_name="hitt-team",
            member_name="human_alice",
            force=False,
        )
    )
    await _dispatch(agent, event)

    agent.shutdown_self.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_busy_human_agent_not_interrupted_on_self_shutdown():
    """A controller-driven round in flight must not be interrupted.

    ``shutdown_member`` already wrote SHUTDOWN_REQUESTED before this event, so
    the in-flight round closes the stream at its own round-end. The gate must
    therefore let the delivery through rather than collapsing the avatar
    mid-turn.
    """
    agent = _make_human_agent("human_alice")
    await _seed_shutdown_requested(agent, "human_alice")
    agent.shutdown_self = AsyncMock()
    agent.has_in_flight_round = MagicMock(return_value=True)

    event = EventMessage.from_event(
        MemberShutdownEvent(
            team_name="hitt-team",
            member_name="human_alice",
            force=False,
        )
    )
    await _dispatch(agent, event)

    agent.shutdown_self.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_shutdown_member_never_wakes_an_already_shutdown_harness():
    """A member that is already gone is never fed, and is not torn down twice.

    The forced path tears the member down inside ``MemberHandler``, which the
    framework fans out *before* ``MessageHandler``'s drain on the same event.
    The drain must therefore find a SHUTDOWN member and drop the delivery
    outright rather than pushing a final message into a dead harness.
    """
    agent = _make_human_agent("human_alice")
    await _seed_shutdown_requested(agent, "human_alice")
    backend = agent.team_backend
    await backend.db.member.update_member_status(
        "human_alice", backend.team_name, MemberStatus.SHUTDOWN.value
    )
    agent.shutdown_self = AsyncMock()
    agent.deliver_input = AsyncMock()

    event = EventMessage.from_event(
        MemberShutdownEvent(
            team_name="hitt-team",
            member_name="human_alice",
            force=False,
        )
    )
    await _dispatch(agent, event)

    agent.shutdown_self.assert_not_awaited()
    agent.deliver_input.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_forced_shutdown_collapses_busy_human_agent():
    """``force=True`` bypasses the grace period and tears down immediately."""
    agent = _make_human_agent("human_alice")
    agent.shutdown_self = AsyncMock()
    agent.has_in_flight_round = MagicMock(return_value=True)

    event = EventMessage.from_event(
        MemberShutdownEvent(
            team_name="hitt-team",
            member_name="human_alice",
            force=True,
        )
    )
    await _dispatch(agent, event)

    agent.shutdown_self.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_human_agent_ignores_other_member_shutdown():
    """A human agent only tears down on its own shutdown event.

    MEMBER_SHUTDOWN targeting a different member must not collapse the
    avatar — it observes nothing about other members' lifecycles.
    """
    agent = _make_human_agent("human_alice")
    agent.shutdown_self = AsyncMock()

    event = EventMessage.from_event(
        MemberShutdownEvent(
            team_name="hitt-team",
            member_name="dev-1",
            force=False,
        )
    )
    await _dispatch(agent, event)

    agent.shutdown_self.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_human_agent_dispatch_delivers_message_broadcast_and_task_claimed():
    """F_14 team events must survive the human-agent whitelist in dispatch.

    The role-aware rendering branches in ``MessageHandler`` /
    ``TaskBoardHandler`` (``hitt.msg_received_for_human`` /
    ``hitt.task_assigned_to_self_human``) are only reachable when
    MESSAGE / BROADCAST / TASK_CLAIMED pass the coarse whitelist in
    ``dispatch``. F_14 shipped those handler branches but left the
    whitelist muting the events, so the controller-facing rendering
    never ran. Drive each event through the real ``dispatch`` and
    assert the framework is triggered with the matching event_type.
    """
    agent = _make_human_agent("human_alice")
    trigger = AsyncMock()
    agent._coordination.dispatcher._framework.trigger = trigger

    models = [
        MessageEvent(
            team_name="hitt-team",
            message_id="m1",
            from_member_name="leader-1",
            to_member_name="human_alice",
        ),
        BroadcastEvent(
            team_name="hitt-team",
            message_id="b1",
            from_member_name="leader-1",
        ),
        TaskClaimedEvent(
            team_name="hitt-team",
            member_name="human_alice",
            task_id="t1",
        ),
    ]
    for model in models:
        trigger.reset_mock()
        event = EventMessage.from_event(model)
        await _dispatch(agent, event)
        trigger.assert_awaited_once()
        assert trigger.await_args.args[0] == event.event_type


@pytest.mark.asyncio
@pytest.mark.level0
async def test_human_agent_dispatch_mutes_task_board_survey_events():
    """Task-board survey events stay muted for a human-agent avatar.

    TASK_CREATED / TASK_UPDATED / ... drive ``_nudge_idle_agent``, which
    would push the avatar to autonomously scan the board for claimable
    work. Only TASK_CLAIMED (a direct assignment to the avatar) is a
    controller notification; survey events must not reach the framework.
    """
    agent = _make_human_agent("human_alice")
    trigger = AsyncMock()
    agent._coordination.dispatcher._framework.trigger = trigger

    event = EventMessage.from_event(
        TaskCreatedEvent(
            team_name="hitt-team",
            task_id="t1",
            status="pending",
        )
    )
    await _dispatch(agent, event)

    trigger.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_human_agent_ignores_other_member_task_claim():
    """A claim targeting someone else must not nudge a human-agent avatar.

    A regular teammate / leader falls through to the board nudge so an
    idle member sees the change (see
    ``test_task_claimed_for_other_member_falls_through_to_board_nudge``).
    A human-agent avatar never autonomously surveys the board, so
    ``on_task_claimed`` short-circuits for a claim addressed to another
    member — no ``list_tasks`` survey, no ``deliver_input``.
    """
    agent = _make_leader(team_name="human-claim-other-team", member_name="human-leader-other")
    await _prepare_backend_db(agent)
    # Role check consults backend.is_human_agent (not TeamRole); persist
    # a HUMAN_AGENT row so async DB queries find it.
    await agent.team_backend.spawn_member(
        member_name="human-leader-other",
        display_name="Leader",
        agent_card=AgentCard(),
        desc="leader as human",
        role=TeamRole.HUMAN_AGENT,
    )

    agent._configurator.task_manager = MagicMock()
    agent._configurator.task_manager.list_tasks = AsyncMock(return_value=[])
    agent._is_agent_running = lambda: False
    agent._start_agent = AsyncMock()
    agent.steer = AsyncMock()

    event = EventMessage.from_event(
        TaskClaimedEvent(
            team_name="human-claim-other-team",
            member_name="dev-1",
            task_id="task-7",
        )
    )
    await agent._coordination.dispatcher.task_board.on_task_claimed(event)

    agent._configurator.task_manager.list_tasks.assert_not_awaited()
    agent._start_agent.assert_not_called()
    agent.steer.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_teammate_does_not_self_shutdown_on_member_shutdown():
    """A non-forced MEMBER_SHUTDOWN is not decided in ``MemberHandler``.

    Graceful teardown rides ``MessageHandler``'s drain and its harness-input
    gate (settle if idle, steer the final messages into a running round
    otherwise), so the member handler must not short-circuit it with a direct
    ``shutdown_self``. Only ``force`` tears a member down from here.
    """
    team_spec = TeamSpec(
        team_name="test-team",
        display_name="test-team",
        leader_member_name="leader-1",
    )
    spec = TeamAgentSpec(agents={"leader": DeepAgentSpec()}, team_name="test-team")
    ctx = TeamRuntimeContext(
        role=TeamRole.TEAMMATE,
        member_name="dev-1",
        desc="dev",
        team_spec=team_spec,
        db_config=DatabaseConfig(db_type="memory"),
    )
    agent = TeamAgent(AgentCard(id="dev-1", name="dev", description="test"))
    agent.configure(spec, ctx)
    agent.shutdown_self = AsyncMock()

    await agent._coordination.dispatcher.member._handle_teammate_member_event(
        EventMessage.from_event(
            MemberShutdownEvent(
                team_name="test-team",
                member_name="dev-1",
                force=False,
            )
        )
    )

    agent.shutdown_self.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_idle_teammate_settles_on_shutdown_without_a_final_round():
    """An idle teammate rides the same gate as a human avatar — no role branch.

    This is the special case that used to exist: only a human agent settled when
    idle, while a teammate was always woken for one more round just to be told it
    was being shut down. Both now settle through the harness-input gate, and the
    shutdown notice arriving as an ordinary message must not wake the harness
    either — that message lands *before* MEMBER_SHUTDOWN does, so a gate keyed on
    the event would be too late.
    """
    team_spec = TeamSpec(
        team_name="test-team",
        display_name="test-team",
        leader_member_name="leader-1",
    )
    spec = TeamAgentSpec(agents={"leader": DeepAgentSpec()}, team_name="test-team")
    ctx = TeamRuntimeContext(
        role=TeamRole.TEAMMATE,
        member_name="dev-1",
        desc="dev",
        team_spec=team_spec,
        db_config=DatabaseConfig(db_type="memory"),
    )
    agent = TeamAgent(AgentCard(id="dev-1", name="dev", description="test"))
    agent.configure(spec, ctx)

    backend = agent.team_backend
    await backend.db.initialize()
    await backend.db.team.create_team(
        team_name="test-team",
        display_name="test-team",
        leader_member_name="leader-1",
    )
    await backend.spawn_member(
        member_name="dev-1",
        display_name="dev-1",
        agent_card=AgentCard(),
        desc="dev",
        status=MemberStatus.READY,
    )
    await backend.db.member.update_member_status("dev-1", "test-team", MemberStatus.SHUTDOWN_REQUESTED.value)

    agent.shutdown_self = AsyncMock()
    agent.deliver_input = AsyncMock()
    assert not agent.has_in_flight_round()

    await agent._coordination.dispatcher.message.on_member_shutdown_drain(
        EventMessage.from_event(
            MemberShutdownEvent(
                team_name="test-team",
                member_name="dev-1",
                force=False,
            )
        )
    )

    agent.shutdown_self.assert_awaited_once()
    agent.deliver_input.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_mailbox_messages_deferred_while_interrupt_pending():
    """Normal mailbox messages should not preempt a pending tool interrupt."""
    agent = _make_leader()
    agent._configurator.message_manager = MagicMock()
    agent._configurator.message_manager.mark_message_read = AsyncMock(return_value=True)
    agent._start_agent = AsyncMock()
    agent.steer = AsyncMock()
    agent.follow_up = AsyncMock()
    agent.has_pending_interrupt = lambda: True

    fake_msg = MagicMock()
    fake_msg.message_id = "msg-normal"
    fake_msg.from_member_name = "dev-2"
    fake_msg.broadcast = False
    fake_msg.timestamp = 1000
    fake_msg.content = "normal mailbox message"
    agent._coordination.dispatcher.message._read_all_unread = AsyncMock(side_effect=[[fake_msg]])

    await agent._coordination.dispatcher.message._process_unread_messages("leader-1")

    agent._configurator.message_manager.mark_message_read.assert_not_called()
    agent._start_agent.assert_not_called()
    agent.steer.assert_not_called()
    agent.follow_up.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_process_unread_delegates_raw_delivered_messages_to_manager():
    """The handler hands every delivered message object to the manager.

    Read-state semantics (direct ``is_read`` rows vs the single broadcast
    watermark) belong to ``TeamMessageManager.mark_messages_read``, not the
    handler. The handler therefore delivers every message to the agent and
    passes the raw delivered objects — all directs AND all broadcasts — to
    the manager in one batch; collapsing broadcasts to their watermark anchor
    is the manager's job (see ``test_message_manager`` for that guard).
    """
    agent = _make_leader()
    agent._configurator.message_manager = MagicMock()
    mark_messages_read = AsyncMock(return_value=3)
    agent._configurator.message_manager.mark_messages_read = mark_messages_read
    # deliver_input is a no-op so the delivered-object collection is exercised
    # without a live harness.
    agent.deliver_input = AsyncMock()
    agent._start_agent = AsyncMock()
    agent.has_pending_interrupt = lambda: False

    def _bc(msg_id: str, ts: int):
        msg = MagicMock()
        msg.message_id = msg_id
        msg.from_member_name = "dev-2"
        msg.broadcast = True
        msg.timestamp = ts
        msg.content = f"broadcast {msg_id}"
        return msg

    def _dm(msg_id: str, ts: int):
        msg = MagicMock()
        msg.message_id = msg_id
        msg.from_member_name = "dev-2"
        msg.broadcast = False
        msg.timestamp = ts
        msg.content = f"direct {msg_id}"
        return msg

    # Newest-first ordering (as _read_all_unread returns). Two directs and
    # three broadcasts — the handler forwards all five untouched.
    agent._coordination.dispatcher.message._read_all_unread = AsyncMock(
        side_effect=[
            [_bc("b3", 3000), _dm("dm-2", 2500), _bc("b2", 2000), _dm("dm-1", 1500), _bc("b1", 1000)],
            [],
        ]
    )

    await agent._coordination.dispatcher.message._process_unread_messages("leader-1")

    # Called once with the raw delivered message objects — every id present,
    # no dedup at the handler layer.
    mark_messages_read.assert_called_once()
    delivered = mark_messages_read.call_args.args[0]
    delivered_ids = {m.message_id for m in delivered}
    assert delivered_ids == {"b3", "b2", "b1", "dm-2", "dm-1"}


@pytest.mark.asyncio
@pytest.mark.level0
async def test_resume_interrupt_forwards_to_runtime_send():
    """A valid interrupt resume is forwarded to the runtime via send.

    The single-supervisor runtime serialises the resume — starting the resume
    round when idle, or steering it into the active one — so there is no
    controller-side pending queue. The controller only validates the resume
    against the pending interrupt and forwards it.
    """
    agent = _make_leader()
    # Make the resume validate against a pending interrupt.
    agent._stream_controller.is_valid_interrupt_resume = lambda _: True
    agent._configurator.harness.send = AsyncMock()

    interactive_input = InteractiveInput()
    interactive_input.update("call-1", {"approved": True, "feedback": "ok", "auto_confirm": False})

    await agent.resume_interrupt(interactive_input)

    agent._configurator.harness.send.assert_awaited_once_with(interactive_input)


@pytest.mark.asyncio
@pytest.mark.level1
async def test_member_status_change_does_not_nudge_about_stale_claims():
    """Leader no longer reaches across processes on a member status change.

    Stale-claim nudging is self-only (each member sweeps its own claims
    on POLL_TASK), so a teammate returning to READY while holding a
    claimed task must not make the leader query tasks or send a message —
    the member handler only logs the transition now.
    """
    agent = _make_leader()
    agent._configurator.task_manager = MagicMock()
    agent._configurator.task_manager.get_tasks_by_assignee = AsyncMock()
    agent._configurator.message_manager = MagicMock()
    agent._configurator.message_manager.send_message = AsyncMock()

    event = EventMessage.from_event(
        MemberStatusChangedEvent(
            team_name="test-team",
            member_name="dev-1",
            old_status="busy",
            new_status="ready",
        )
    )
    await agent._coordination.dispatcher.member._handle_leader_member_event(event)

    agent._configurator.task_manager.get_tasks_by_assignee.assert_not_called()
    agent._configurator.message_manager.send_message.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_task_claimed_for_other_member_falls_through_to_board_nudge():
    """An idle leader observing a teammate claim is nudged with the updated board.

    TASK_CLAIMED carries ``member_name=<assignee>``; when it is not the
    local member, the handler must still feed the current board into
    the local agent so an idle leader does not miss the change until
    the next stale-pending poll.
    """
    agent = _make_leader()
    incomplete_task = MagicMock()
    incomplete_task.task_id = "task-7"
    incomplete_task.title = "Investigate crash"
    incomplete_task.content = "Reproduce and root-cause"
    incomplete_task.status = "in_progress"
    incomplete_task.assignee = "dev-1"
    incomplete_task.updated_at = 1_700_000_000_000

    agent._configurator.task_manager = MagicMock()
    agent._configurator.task_manager.list_tasks = AsyncMock(return_value=[incomplete_task])
    agent._is_agent_running = lambda: False
    # The handler always routes through deliver_input; the supervisor decides
    # steer-vs-new-round by phase, so the test asserts on the delivery seam.
    agent.deliver_input = AsyncMock()

    event = EventMessage.from_event(
        TaskClaimedEvent(
            team_name="test-team",
            member_name="dev-1",
            task_id="task-7",
        )
    )
    await agent._coordination.dispatcher.task_board.on_task_claimed(event)

    agent._configurator.task_manager.list_tasks.assert_awaited_once_with()
    agent.deliver_input.assert_awaited_once()
    content = agent.deliver_input.await_args.args[0]
    assert "task-7" in content
    assert "Investigate crash" in content


@pytest.mark.asyncio
@pytest.mark.level0
async def test_submitted_for_review_wakes_the_reviewer():
    """A member named in the reviewer list is steered to verify the task."""
    agent = _make_teammate()  # member_name = dev-1
    agent._configurator.task_manager = MagicMock()
    agent.deliver_input = AsyncMock()

    event = EventMessage.from_event(
        TaskSubmittedForReviewEvent(
            team_name="test-team",
            member_name="author-1",
            task_id="task-9",
            reviewer=["dev-1"],
        )
    )
    await agent._coordination.dispatcher.task_board.on_task_submitted_for_review(event)

    agent.deliver_input.assert_awaited_once()
    content = agent.deliver_input.await_args.args[0]
    assert "task-9" in content


@pytest.mark.asyncio
@pytest.mark.level1
async def test_submitted_for_review_ignored_by_non_reviewer_teammate():
    """A teammate not on the reviewer list is not nudged (no claimable growth)."""
    agent = _make_teammate()  # member_name = dev-1
    agent._configurator.task_manager = MagicMock()
    agent.deliver_input = AsyncMock()

    event = EventMessage.from_event(
        TaskSubmittedForReviewEvent(
            team_name="test-team",
            member_name="author-1",
            task_id="task-9",
            reviewer=["someone-else"],
        )
    )
    await agent._coordination.dispatcher.task_board.on_task_submitted_for_review(event)

    agent.deliver_input.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_revision_requested_steers_the_author():
    """A verify fail steers the author (member_name) back with the feedback."""
    agent = _make_teammate()  # member_name = dev-1
    agent._configurator.task_manager = MagicMock()
    agent.deliver_input = AsyncMock()

    event = EventMessage.from_event(
        TaskRevisionRequestedEvent(
            team_name="test-team",
            member_name="dev-1",
            task_id="task-9",
            feedback="add tests",
        )
    )
    await agent._coordination.dispatcher.task_board.on_task_revision_requested(event)

    agent.deliver_input.assert_awaited_once()
    content = agent.deliver_input.await_args.args[0]
    assert "task-9" in content
    assert "add tests" in content


@pytest.mark.asyncio
@pytest.mark.level0
async def test_verified_frees_the_author():
    """A verify pass steers the author back to the board (it was held in review)."""
    agent = _make_teammate()  # member_name = dev-1
    agent._configurator.task_manager = MagicMock()
    agent.deliver_input = AsyncMock()

    event = EventMessage.from_event(
        TaskVerifiedEvent(
            team_name="test-team",
            member_name="dev-1",
            task_id="task-9",
        )
    )
    await agent._coordination.dispatcher.task_board.on_task_verified(event)

    agent.deliver_input.assert_awaited_once()
    content = agent.deliver_input.await_args.args[0]
    assert "task-9" in content


@pytest.mark.asyncio
@pytest.mark.level1
async def test_task_claimed_for_other_member_nudges_leader_via_steer_when_busy():
    """A leader already running a round is nudged via steer on a teammate claim.

    Previously the ``on_task_board_event`` guard on ``has_in_flight_round``
    silently dropped the nudge.  After the fix, ``deliver_input`` handles
    the busy state internally (steer / pending_inputs), so the board
    context still reaches the leader.
    """
    agent = _make_leader()
    incomplete_task = MagicMock()
    incomplete_task.task_id = "task-8"
    incomplete_task.title = "In progress"
    incomplete_task.content = "Working"
    incomplete_task.status = "in_progress"
    incomplete_task.assignee = "dev-1"
    incomplete_task.updated_at = 1_700_000_000_000

    agent._configurator.task_manager = MagicMock()
    agent._configurator.task_manager.list_tasks = AsyncMock(return_value=[incomplete_task])

    agent._is_agent_running = lambda: True
    # Busy or idle, the handler delivers the board context the same way; the
    # supervisor steers it into the running round instead of dropping it.
    agent.deliver_input = AsyncMock()

    event = EventMessage.from_event(
        TaskClaimedEvent(
            team_name="test-team",
            member_name="dev-1",
            task_id="task-8",
        )
    )
    await agent._coordination.dispatcher.task_board.on_task_claimed(event)

    # Leader is busy → board context still delivered (not silently dropped).
    agent._configurator.task_manager.list_tasks.assert_awaited_once()
    agent.deliver_input.assert_awaited_once()
    content = agent.deliver_input.await_args.args[0]
    assert "task-8" in content


@pytest.mark.asyncio
@pytest.mark.level0
async def test_task_claimed_for_self_uses_teammate_template():
    """Self-claim by a regular member keeps the teammate-style prompt.

    Regression guard for the role-aware branch in ``on_task_claimed``:
    when ``is_human_agent(member_name)`` is False, the assignee sees the
    existing ``[任务指派]`` text that urges them to call ``view_task`` and
    work on the task autonomously.
    """
    agent = _make_leader()
    # Make sure the leader is NOT registered as a human-agent member —
    # the default after _make_leader is an empty roster, but assert it
    # explicitly so the test does not silently drift.
    assert "leader-1" not in await agent.team_backend.human_agent_names()

    agent._configurator.task_manager = MagicMock()
    agent._configurator.task_manager.get = AsyncMock(return_value=MagicMock(title="Fix bug"))
    agent._is_agent_running = lambda: False
    agent.deliver_input = AsyncMock()

    event = EventMessage.from_event(
        TaskClaimedEvent(
            team_name="test-team",
            member_name="leader-1",
            task_id="task-42",
        )
    )
    await agent._coordination.dispatcher.task_board.on_task_claimed(event)

    agent.deliver_input.assert_awaited_once()
    content = agent.deliver_input.await_args.args[0]
    assert "[任务指派]" in content
    assert "task-42" in content
    # Teammate prompt steers toward autonomous execution via view_task.
    assert "view_task" in content
    # Must not pick the controller-facing HITT variant.
    assert "控制者" not in content


@pytest.mark.asyncio
@pytest.mark.level0
async def test_task_revoked_for_self_steers_member_off_task():
    """A member whose claimed task is reassigned away is steered off it.

    The revoke targets the former assignee (payload.member_name == self),
    so the handler delivers the ``[任务撤回]`` prompt telling the member to
    stop and re-survey the board via ``view_task``.
    """
    agent = _make_leader()
    agent._is_agent_running = lambda: False
    agent.deliver_input = AsyncMock()

    event = EventMessage.from_event(
        TaskRevokedEvent(
            team_name="test-team",
            member_name="leader-1",
            task_id="task-42",
        )
    )
    await agent._coordination.dispatcher.task_board.on_task_revoked(event)

    agent.deliver_input.assert_awaited_once()
    content = agent.deliver_input.await_args.args[0]
    assert "[任务撤回]" in content
    assert "task-42" in content
    assert "view_task" in content


@pytest.mark.asyncio
@pytest.mark.level1
async def test_task_revoked_for_other_member_is_ignored():
    """A revoke for another member is ignored — no deliver_input.

    The reset already fired TASK_RELEASED to nudge the idle pool; the
    revoke is a targeted notice only for the member who lost the task.
    """
    agent = _make_leader()
    agent._is_agent_running = lambda: False
    agent.deliver_input = AsyncMock()

    event = EventMessage.from_event(
        TaskRevokedEvent(
            team_name="test-team",
            member_name="dev-1",
            task_id="task-9",
        )
    )
    await agent._coordination.dispatcher.task_board.on_task_revoked(event)

    agent.deliver_input.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_task_cancelled_for_self_steers_member_off_task():
    """A member whose claimed task is cancelled is steered off it via the
    [任务取消] prompt (stop working + re-survey the board)."""
    agent = _make_leader()
    agent._is_agent_running = lambda: False
    agent.deliver_input = AsyncMock()

    event = EventMessage.from_event(
        TaskCancelledEvent(team_name="test-team", member_name="leader-1", task_id="task-42")
    )
    await agent._coordination.dispatcher.task_board.on_task_cancelled(event)

    agent.deliver_input.assert_awaited_once()
    content = agent.deliver_input.await_args.args[0]
    assert "[任务取消]" in content
    assert "task-42" in content
    assert "view_task" in content


@pytest.mark.asyncio
@pytest.mark.level0
async def test_task_updated_for_self_tells_member_to_reread():
    """A member whose claimed task's content was edited is told to re-read via
    the [任务变更] prompt; it keeps the task (no re-claim)."""
    agent = _make_leader()
    agent._is_agent_running = lambda: False
    agent.deliver_input = AsyncMock()

    event = EventMessage.from_event(
        TaskUpdatedEvent(team_name="test-team", member_name="leader-1", task_id="task-42")
    )
    await agent._coordination.dispatcher.task_board.on_task_updated(event)

    agent.deliver_input.assert_awaited_once()
    content = agent.deliver_input.await_args.args[0]
    assert "[任务变更]" in content
    assert "task-42" in content
    assert "view_task" in content


@pytest.mark.asyncio
@pytest.mark.level0
async def test_dispatch_routes_targeted_task_events_to_handlers():
    """Integration: the real dispatch entry (EVENT_METHOD_MAP + framework)
    routes TASK_REVOKED / TASK_CANCELLED / TASK_UPDATED to their targeted
    self-branches — verified through dispatcher.dispatch, not by hand-calling
    the handler methods (closes the routing gap the unit tests skipped)."""
    cases = (
        (TaskRevokedEvent(team_name="test-team", member_name="leader-1", task_id="t-1"), "[任务撤回]"),
        (TaskCancelledEvent(team_name="test-team", member_name="leader-1", task_id="t-2"), "[任务取消]"),
        (TaskUpdatedEvent(team_name="test-team", member_name="leader-1", task_id="t-3"), "[任务变更]"),
    )
    for event_model, marker in cases:
        agent = _make_leader()
        agent.deliver_input = AsyncMock()
        await _dispatch(agent, EventMessage.from_event(event_model))
        agent.deliver_input.assert_awaited_once()
        assert marker in agent.deliver_input.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.level0
async def test_task_claimed_for_self_uses_human_template_when_human_agent():
    """Self-claim by a human-agent avatar renders the controller-facing prompt.

    When the current member is registered as a human-agent, the
    self-assignment branch must use ``hitt.task_assigned_to_self_human``
    so the avatar LLM frames the event as a notification for its
    controller (not as a self-execution prompt). The task title is
    inlined so the controller sees what was assigned without a separate
    ``view_task`` round-trip.
    """
    agent = _make_leader(team_name="human-claim-self-team", member_name="human-leader-self")
    await _prepare_backend_db(agent)
    # Register the leader's member_name as a human-agent member. The
    # role check in TaskBoardHandler only consults
    # ``backend.is_human_agent`` — persist a HUMAN_AGENT row so async
    # DB queries find it.
    await agent.team_backend.spawn_member(
        member_name="human-leader-self",
        display_name="Leader",
        agent_card=AgentCard(),
        desc="leader as human",
        role=TeamRole.HUMAN_AGENT,
    )

    task_row = MagicMock()
    task_row.title = "Write design doc"
    agent._configurator.task_manager = MagicMock()
    agent._configurator.task_manager.get = AsyncMock(return_value=task_row)
    agent._is_agent_running = lambda: False
    agent.deliver_input = AsyncMock()

    event = EventMessage.from_event(
        TaskClaimedEvent(
            team_name="human-claim-self-team",
            member_name="human-leader-self",
            task_id="task-7",
        )
    )
    await agent._coordination.dispatcher.task_board.on_task_claimed(event)

    agent._configurator.task_manager.get.assert_awaited_once_with("task-7")
    agent.deliver_input.assert_awaited_once()
    content = agent.deliver_input.await_args.args[0]
    # Controller-facing HITT event tag and inlined title.
    assert 'kind="task-assigned"' in content
    assert 'for="controller"' in content
    assert "task-7" in content
    assert "Write design doc" in content
    # Must not show the teammate guidance to autonomously call view_task.
    assert "view_task" not in content
    # Strict prohibition: the avatar LLM must see that autonomous behavior
    # is forbidden and that it should stay silent until the controller
    # explicitly instructs via Inbox. Without these keywords the model
    # tends to drift into autonomous tool calls or acknowledgements.
    assert "严格禁止" in content
    assert "保持静默" in content
    assert "send_message" in content
    assert "member_complete_task" in content


@pytest.mark.asyncio
@pytest.mark.level1
async def test_task_claimed_for_human_self_swallows_title_lookup_error():
    """Title lookup failure must not break the dispatch loop.

    ``task_manager.get`` raising is logged + swallowed by the handler;
    the prompt still goes out with an empty title placeholder so the
    avatar still gets notified.

    Role is mocked via ``is_human_agent``: this case only exercises
    title-lookup exception swallowing, not DB-backed HUMAN_AGENT
    persistence (avoids in-memory sqlite GC segfault flakes under xdist).
    """
    agent = _make_leader(team_name="human-claim-error-team", member_name="human-leader-error")
    agent.team_backend.is_human_agent = AsyncMock(return_value=True)

    agent._configurator.task_manager = MagicMock()
    agent._configurator.task_manager.get = AsyncMock(side_effect=RuntimeError("db down"))
    agent._is_agent_running = lambda: False
    agent.deliver_input = AsyncMock()

    event = EventMessage.from_event(
        TaskClaimedEvent(
            team_name="human-claim-error-team",
            member_name="human-leader-error",
            task_id="task-9",
        )
    )
    await agent._coordination.dispatcher.task_board.on_task_claimed(event)

    agent.deliver_input.assert_awaited_once()
    content = agent.deliver_input.await_args.args[0]
    assert 'kind="task-assigned"' in content
    assert 'for="controller"' in content
    assert "task-9" in content


@pytest.mark.level0
def test_format_message_uses_teammate_template_when_not_human():
    """Default rendering keeps the teammate-style ``dispatcher.msg_received``."""
    agent = _make_leader()
    handler = agent._coordination.dispatcher.message

    msg = MagicMock()
    msg.message_id = "msg-1"
    msg.from_member_name = "dev-1"
    msg.content = "ping"
    msg.broadcast = False
    msg.timestamp = 1_700_000_000_000

    expanded = ExpandedMessage(body=msg.content, is_template=False)
    text = handler._format_message(msg, expanded=expanded, is_human_agent=False, now_ms=1_700_000_000_000)
    assert "msg-1" in text
    assert "dev-1" in text
    assert "ping" in text
    # Teammate template carries the autonomous-reply guidance.
    assert "send_message" in text
    # And must not have leaked the controller-facing wording.
    assert "控制者" not in text


@pytest.mark.level0
def test_format_message_uses_human_template_when_human_agent():
    """HITT rendering frames the message as a for-controller notification.

    Distinguishes direct vs broadcast through the ``msg_type`` field and
    embeds the autonomy-suppressing tip so the avatar LLM does not
    auto-trigger ``send_message`` on team-side messages.
    """
    agent = _make_leader()
    handler = agent._coordination.dispatcher.message

    direct = MagicMock()
    direct.message_id = "msg-direct"
    direct.from_member_name = "leader"
    direct.content = "are you around?"
    direct.broadcast = False
    direct.timestamp = 1_700_000_000_000

    direct_expanded = ExpandedMessage(body=direct.content, is_template=False)
    direct_text = handler._format_message(
        direct, expanded=direct_expanded, is_human_agent=True, now_ms=1_700_000_000_000
    )
    assert 'type="direct"' in direct_text
    assert 'for="controller"' in direct_text
    assert "msg-direct" in direct_text
    assert "are you around?" in direct_text
    # Strict prohibition keywords — the body must explicitly forbid
    # autonomous replies (send_message), require the avatar to stay
    # silent, and frame the input as a controller-facing notification
    # rather than something to act on.
    assert "严格禁止" in direct_text
    assert "保持静默" in direct_text
    assert "send_message" in direct_text

    bcast = MagicMock()
    bcast.message_id = "msg-bcast"
    bcast.from_member_name = "leader"
    bcast.content = "stand-up in 5"
    bcast.broadcast = True
    bcast.timestamp = 1_700_000_000_000

    bcast_expanded = ExpandedMessage(body=bcast.content, is_template=False)
    bcast_text = handler._format_message(
        bcast, expanded=bcast_expanded, is_human_agent=True, now_ms=1_700_000_000_000
    )
    assert 'type="broadcast"' in bcast_text
    assert 'for="controller"' in bcast_text
    assert "严格禁止" in bcast_text
    assert "保持静默" in bcast_text


def _make_claimed_task(
    task_id: str,
    assignee: str,
    *,
    updated_at: int | None,
    title: str = "Fix bug",
):
    task = MagicMock()
    task.task_id = task_id
    task.title = title
    task.content = f"Work on {task_id}"
    task.status = "in_progress"
    task.assignee = assignee
    task.updated_at = updated_at
    return task


def _make_pending_task(
    task_id: str,
    *,
    updated_at: int | None,
    title: str = "Pending work",
    assignee: str | None = None,
):
    task = MagicMock()
    task.task_id = task_id
    task.title = title
    task.content = f"Work on {task_id}"
    task.status = "pending"
    task.assignee = assignee
    task.updated_at = updated_at
    return task


def _stub_tasks_by_status(
    agent: TeamAgent,
    *,
    planning: list | None = None,
    in_progress: list | None = None,
    pending: list | None = None,
) -> MagicMock:
    """Stub ``list_tasks`` so each condition query returns its own rows.

    The claim sweep queries planning / in_progress first and only falls back
    to pending when it found no active task, so splitting the rows per
    condition is what makes that fallback observable.
    """
    by_status = {
        "planning": planning or [],
        "in_progress": in_progress or [],
        "pending": pending or [],
    }
    task_manager = MagicMock()

    async def _list_tasks(status: str | None = None):
        return list(by_status.get(status, []))

    task_manager.list_tasks = AsyncMock(side_effect=_list_tasks)
    agent._configurator.task_manager = task_manager
    return task_manager


def _set_idle(agent: TeamAgent, seconds: float) -> None:
    """Put the member's runtime idle clock ``seconds`` into the past.

    Autonomous stall detection reads this process-local clock rather than
    ``task.updated_at`` (F_65), so this is what drives the sweeps.
    """
    agent._state.idle_since = time.monotonic() - seconds


def _set_busy(agent: TeamAgent) -> None:
    """Mark the member mid-round: a busy member has no idle clock at all."""
    agent._state.idle_since = None


def _stub_free_roster(agent: TeamAgent, *, free: bool = True) -> None:
    """Give the leader a roster with (or without) an idle teammate on it."""
    status = MemberStatus.READY.value if free else MemberStatus.BUSY.value
    backend = MagicMock()
    backend.list_member_roster = AsyncMock(
        return_value=[MemberRosterEntry(member_name="dev-1", display_name="Dev", status=status)],
    )
    agent._configurator.team_backend = backend


@pytest.mark.asyncio
@pytest.mark.level1
async def test_stale_claim_leader_ignores_other_members_claim():
    """Stale-claim nudging is self-only: a leader never messages another member.

    The leader sweeps only tasks assigned to itself; a stale claim held
    by a teammate is that teammate's own POLL_TASK concern, so the
    leader neither messages the assignee nor feeds its own loop.
    """
    agent = _make_leader()
    stale_task = _make_claimed_task("task-1", assignee="dev-1", updated_at=0)
    _set_idle(agent, 700)

    agent._configurator.task_manager = MagicMock()
    agent._configurator.task_manager.list_tasks = AsyncMock(return_value=[stale_task])
    agent._configurator.message_manager = MagicMock()
    agent._configurator.message_manager.send_message = AsyncMock()
    agent.deliver_input = AsyncMock()

    await agent._coordination.dispatcher.stale_task._check_stale_claimed_tasks()

    # The two conditions the member itself is expected to push, plus the
    # assigned-but-unstarted backlog it falls back to once it holds no
    # active task. IN_REVIEW is excluded either way: an author idle while
    # reviewers decide is waiting by design, not stalling (F_65).
    surveyed = {c.kwargs.get("status") for c in agent._configurator.task_manager.list_tasks.await_args_list}
    assert surveyed == {"planning", "in_progress", "pending"}
    agent._configurator.message_manager.send_message.assert_not_called()
    agent.deliver_input.assert_not_called()
    assert "task-1" not in agent._coordination.dispatcher.stale_task._last_stale_nudge


@pytest.mark.asyncio
@pytest.mark.level1
async def test_stale_claim_leader_self_nudges_own_claim():
    """A leader idle on its own active task self-nudges, id + title only.

    Delivery is an append (``use_steer=False``) and the body must not
    dump the full task content — the member reads details via view_task.
    """
    agent = _make_leader()
    own_task = _make_claimed_task("task-1", assignee="leader-1", updated_at=0)
    _set_idle(agent, 700)

    agent._configurator.task_manager = MagicMock()
    agent._configurator.task_manager.list_tasks = AsyncMock(return_value=[own_task])
    agent.deliver_input = AsyncMock()

    await agent._coordination.dispatcher.stale_task._check_stale_claimed_tasks()

    agent.deliver_input.assert_awaited_once()
    body = agent.deliver_input.await_args.args[0]
    assert agent.deliver_input.await_args.kwargs.get("use_steer") is False
    assert "task-1" in body
    assert "Work on task-1" not in body
    assert "task-1" in agent._coordination.dispatcher.stale_task._last_stale_nudge


@pytest.mark.asyncio
@pytest.mark.level1
async def test_stale_claim_nudges_an_unstarted_assignment():
    """A task assigned to this member but never started is swept too.

    Targeted assignment is announced by one transient TASK_CLAIMED event; a
    member that was down or missed it would otherwise sit on the task
    forever, since the leader's stale-PENDING self-prompt only covers
    *unassigned* work. The body names the task's current condition so the
    member knows it still has to claim it rather than resume it.
    """
    agent = _make_teammate()
    agent._state.team_member = None
    assigned = _make_pending_task("task-p1", updated_at=0, assignee="dev-1")
    _set_idle(agent, 700)

    _stub_tasks_by_status(agent, pending=[assigned])
    agent.deliver_input = AsyncMock()

    await agent._coordination.dispatcher.stale_task._check_stale_claimed_tasks()

    agent.deliver_input.assert_awaited_once()
    body = agent.deliver_input.await_args.args[0]
    assert agent.deliver_input.await_args.kwargs.get("use_steer") is False
    assert "task-p1" in body
    assert "pending" in body
    # Minimal body: the member reads the details through view_task.
    assert "Work on task-p1" not in body
    assert "task-p1" in agent._coordination.dispatcher.stale_task._last_stale_nudge


@pytest.mark.asyncio
@pytest.mark.level1
async def test_stale_claim_backlog_yields_to_an_active_task():
    """Queued assignments are a normal queue, not a stall.

    ``claim_task`` allows one active task per member, so a member already
    holding active work could not start the queued one even if nudged —
    the backlog is a fallback for an empty active set, never an addition.
    """
    agent = _make_teammate()
    agent._state.team_member = None
    active = _make_claimed_task("task-a", assignee="dev-1", updated_at=0)
    queued = _make_pending_task("task-p2", updated_at=0, assignee="dev-1")
    _set_idle(agent, 700)

    _stub_tasks_by_status(agent, in_progress=[active], pending=[queued])
    agent.deliver_input = AsyncMock()

    await agent._coordination.dispatcher.stale_task._check_stale_claimed_tasks()

    agent.deliver_input.assert_awaited_once()
    assert "task-a" in agent.deliver_input.await_args.args[0]
    assert "task-p2" not in agent._coordination.dispatcher.stale_task._last_stale_nudge


@pytest.mark.asyncio
@pytest.mark.level1
async def test_stale_claim_backlog_nudges_only_the_earliest_assignment():
    """With several assignments queued, only the oldest one is nudged.

    Nudging the whole queue would just produce one-active refusals.
    """
    agent = _make_teammate()
    agent._state.team_member = None
    older = _make_pending_task("task-p4", updated_at=100, assignee="dev-1")
    newer = _make_pending_task("task-p3", updated_at=900, assignee="dev-1")
    _set_idle(agent, 700)

    _stub_tasks_by_status(agent, pending=[newer, older])
    agent.deliver_input = AsyncMock()

    await agent._coordination.dispatcher.stale_task._check_stale_claimed_tasks()

    agent.deliver_input.assert_awaited_once()
    assert "task-p4" in agent.deliver_input.await_args.args[0]
    assert "task-p3" not in agent._coordination.dispatcher.stale_task._last_stale_nudge


@pytest.mark.asyncio
@pytest.mark.level1
async def test_stale_claim_ignores_unassigned_pending():
    """Unclaimed work belongs to the leader's stale-PENDING sweep, not here.

    The two sweeps partition the board by assignee and must not overlap:
    this one takes ``assignee == self``, the leader's takes ``assignee``
    empty.
    """
    agent = _make_teammate()
    agent._state.team_member = None
    unclaimed = _make_pending_task("task-p5", updated_at=0)
    _set_idle(agent, 700)

    _stub_tasks_by_status(agent, pending=[unclaimed])
    agent.deliver_input = AsyncMock()

    await agent._coordination.dispatcher.stale_task._check_stale_claimed_tasks()

    agent.deliver_input.assert_not_called()
    assert "task-p5" not in agent._coordination.dispatcher.stale_task._last_stale_nudge


@pytest.mark.asyncio
@pytest.mark.level1
async def test_stale_claim_recently_idle_does_not_nudge():
    """A member that only just went idle is under the threshold and skipped."""
    agent = _make_leader()
    own_task = _make_claimed_task("task-2", assignee="leader-1", updated_at=0)
    _set_idle(agent, 5)

    agent._configurator.task_manager = MagicMock()
    agent._configurator.task_manager.list_tasks = AsyncMock(return_value=[own_task])
    agent.deliver_input = AsyncMock()

    await agent._coordination.dispatcher.stale_task._check_stale_claimed_tasks()

    agent.deliver_input.assert_not_called()
    assert "task-2" not in agent._coordination.dispatcher.stale_task._last_stale_nudge


@pytest.mark.asyncio
@pytest.mark.level1
async def test_stale_claim_busy_member_is_never_stalled():
    """A member mid-round is never nudged, however ancient its task row is.

    ``updated_at`` is 0 (epoch) here, which the pre-F_65 sweep would have
    read as a huge stall. Only the idle clock decides now, and a busy member
    has none — "busy" is simply unrepresentable as a stall.
    """
    agent = _make_teammate()
    agent._state.team_member = None
    own_task = _make_claimed_task("task-4", assignee="dev-1", updated_at=0)
    _set_busy(agent)

    agent._configurator.task_manager = MagicMock()
    agent._configurator.task_manager.list_tasks = AsyncMock(return_value=[own_task])
    agent.deliver_input = AsyncMock()

    await agent._coordination.dispatcher.stale_task._check_stale_claimed_tasks()

    agent.deliver_input.assert_not_called()
    assert "task-4" not in agent._coordination.dispatcher.stale_task._last_stale_nudge


@pytest.mark.asyncio
@pytest.mark.level1
async def test_stale_claim_throttles_follow_up_polls():
    """After one nudge, follow-up polls in the same window do not re-nudge."""
    agent = _make_leader()
    stale_task = _make_claimed_task("task-1b", assignee="leader-1", updated_at=0)
    _set_idle(agent, 700)

    agent._configurator.task_manager = MagicMock()
    agent._configurator.task_manager.list_tasks = AsyncMock(return_value=[stale_task])
    agent.deliver_input = AsyncMock()

    await agent._coordination.dispatcher.stale_task._check_stale_claimed_tasks()
    await agent._coordination.dispatcher.stale_task._check_stale_claimed_tasks()

    agent.deliver_input.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_stale_claim_self_nudge_when_idle():
    """Teammate feeds its own loop when idle on a self-owned active task."""
    agent = _make_teammate()
    agent._state.team_member = None
    own_task = _make_claimed_task("task-3", assignee="dev-1", updated_at=0)
    _set_idle(agent, 700)

    agent._configurator.task_manager = MagicMock()
    agent._configurator.task_manager.list_tasks = AsyncMock(return_value=[own_task])
    agent.deliver_input = AsyncMock()

    await agent._coordination.dispatcher.stale_task._check_stale_claimed_tasks()

    agent.deliver_input.assert_awaited_once()
    content = agent.deliver_input.await_args.args[0]
    assert "task-3" in content


@pytest.mark.asyncio
@pytest.mark.level1
async def test_stale_claim_escalates_to_leader_after_repeated_windows():
    """Self-nudging that never lands escalates the stall to the leader once.

    The stalled member reports *itself* to the leader — the leader neither
    polls member state nor reaches across processes to nudge it (F_53).
    """
    agent = _make_teammate()
    agent._state.team_member = None
    own_task = _make_claimed_task("task-7", assignee="dev-1", updated_at=0)

    agent._configurator.task_manager = MagicMock()
    agent._configurator.task_manager.list_tasks = AsyncMock(return_value=[own_task])
    backend = MagicMock()
    backend.resolve_leader_member_name = AsyncMock(return_value="leader-1")
    agent._configurator.team_backend = backend
    agent._configurator.message_manager = MagicMock()
    agent._configurator.message_manager.send_message = AsyncMock()
    agent.deliver_input = AsyncMock()

    handler = agent._coordination.dispatcher.stale_task
    # Each window: idle past the threshold, sweep, then drop the throttle so
    # the next sweep counts as the next consecutive window.
    for _ in range(handler._STALE_CLAIM_ESCALATE_STREAK):
        _set_idle(agent, 700)
        handler._last_stale_nudge.clear()
        await handler._check_stale_claimed_tasks()

    assert handler._stale_claim_streak["task-7"] == handler._STALE_CLAIM_ESCALATE_STREAK
    agent._configurator.message_manager.send_message.assert_awaited_once()
    kwargs = agent._configurator.message_manager.send_message.await_args.kwargs
    assert kwargs["to_member_name"] == "leader-1"
    assert kwargs["from_member_name"] == "dev-1"
    assert "task-7" in kwargs["content"]

    # A further stale window must not re-report the same stall.
    _set_idle(agent, 700)
    handler._last_stale_nudge.clear()
    await handler._check_stale_claimed_tasks()
    agent._configurator.message_manager.send_message.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_stale_claim_throttle_drops_unrelated_entries():
    """Bookkeeping for tasks that left the owned-active set is cleaned up."""
    agent = _make_leader()
    still_claimed = _make_claimed_task("task-5", assignee="leader-1", updated_at=0)
    _set_idle(agent, 700)

    agent._configurator.task_manager = MagicMock()
    agent._configurator.task_manager.list_tasks = AsyncMock(return_value=[still_claimed])
    agent.deliver_input = AsyncMock()

    handler = agent._coordination.dispatcher.stale_task
    handler._last_stale_nudge["task-5"] = 0.0
    handler._last_stale_nudge["task-6"] = 0.0
    handler._stale_claim_streak["task-6"] = 2
    handler._escalated_claims.add("task-6")

    await handler._check_stale_claimed_tasks()

    assert "task-6" not in handler._last_stale_nudge
    assert "task-6" not in handler._stale_claim_streak
    assert "task-6" not in handler._escalated_claims
    assert "task-5" in handler._last_stale_nudge


@pytest.mark.asyncio
@pytest.mark.level1
async def test_stale_pending_leader_self_nudges_with_hint():
    """An idle leader self-prompts about unclaimed work while someone is free.

    The prompt lists tasks by id + title only (no content dump) and is
    appended rather than steered.
    """
    agent = _make_leader()
    stale = _make_pending_task("p-1", updated_at=0, title="Argue for ACP")
    _set_idle(agent, 700)
    _stub_free_roster(agent)

    agent._configurator.task_manager = MagicMock()
    agent._configurator.task_manager.list_tasks = AsyncMock(return_value=[stale])
    agent.deliver_input = AsyncMock()

    await agent._coordination.dispatcher.stale_task._check_stale_pending_tasks()

    agent._configurator.task_manager.list_tasks.assert_awaited_once_with(status="pending")
    agent.deliver_input.assert_awaited_once()
    content = agent.deliver_input.await_args.args[0]
    assert agent.deliver_input.await_args.kwargs.get("use_steer") is False
    assert "p-1" in content
    assert "Argue for ACP" in content
    assert "Work on p-1" not in content
    assert "send_message" in content
    assert "claim_task" in content
    assert "p-1" in agent._coordination.dispatcher.stale_task._last_pending_nudge


@pytest.mark.asyncio
@pytest.mark.level1
async def test_stale_pending_skipped_when_every_member_is_busy():
    """Unclaimed work with nobody free is a normal queue, not a stall.

    Prompting the leader here would be noise: there is no free member to
    hand the work to, so the queue is exactly what it should be.
    """
    agent = _make_leader()
    stale = _make_pending_task("p-6", updated_at=0)
    _set_idle(agent, 700)
    _stub_free_roster(agent, free=False)

    agent._configurator.task_manager = MagicMock()
    agent._configurator.task_manager.list_tasks = AsyncMock(return_value=[stale])
    agent.deliver_input = AsyncMock()

    await agent._coordination.dispatcher.stale_task._check_stale_pending_tasks()

    agent.deliver_input.assert_not_called()
    assert "p-6" not in agent._coordination.dispatcher.stale_task._last_pending_nudge


@pytest.mark.asyncio
@pytest.mark.level1
async def test_stale_pending_skips_already_assigned_task():
    """A PENDING task that already has an assignee is nobody's stall."""
    agent = _make_leader()
    assigned = _make_pending_task("p-7", updated_at=0, assignee="dev-1")
    _set_idle(agent, 700)
    _stub_free_roster(agent)

    agent._configurator.task_manager = MagicMock()
    agent._configurator.task_manager.list_tasks = AsyncMock(return_value=[assigned])
    agent.deliver_input = AsyncMock()

    await agent._coordination.dispatcher.stale_task._check_stale_pending_tasks()

    agent.deliver_input.assert_not_called()
    assert "p-7" not in agent._coordination.dispatcher.stale_task._last_pending_nudge


@pytest.mark.asyncio
@pytest.mark.level1
async def test_stale_pending_busy_leader_skipped():
    """A leader mid-round is not prompted: it is not idle on the work."""
    agent = _make_leader()
    stale = _make_pending_task("p-2", updated_at=0)
    _set_busy(agent)
    _stub_free_roster(agent)

    agent._configurator.task_manager = MagicMock()
    agent._configurator.task_manager.list_tasks = AsyncMock(return_value=[stale])
    agent.deliver_input = AsyncMock()

    await agent._coordination.dispatcher.stale_task._check_stale_pending_tasks()

    agent.deliver_input.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_stale_pending_recently_idle_leader_skipped():
    """A leader that only just went idle is under the threshold and skipped."""
    agent = _make_leader()
    stale = _make_pending_task("p-3", updated_at=0)
    _set_idle(agent, 5)
    _stub_free_roster(agent)

    agent._configurator.task_manager = MagicMock()
    agent._configurator.task_manager.list_tasks = AsyncMock(return_value=[stale])
    agent.deliver_input = AsyncMock()

    await agent._coordination.dispatcher.stale_task._check_stale_pending_tasks()

    agent.deliver_input.assert_not_called()
    assert "p-3" not in agent._coordination.dispatcher.stale_task._last_pending_nudge


@pytest.mark.asyncio
@pytest.mark.level1
async def test_stale_pending_throttled_after_first_nudge():
    """Follow-up polls inside the same window should not re-nudge."""
    agent = _make_leader()
    stale = _make_pending_task("p-4", updated_at=0)
    _set_idle(agent, 700)
    _stub_free_roster(agent)

    agent._configurator.task_manager = MagicMock()
    agent._configurator.task_manager.list_tasks = AsyncMock(return_value=[stale])
    agent.deliver_input = AsyncMock()

    await agent._coordination.dispatcher.stale_task._check_stale_pending_tasks()
    await agent._coordination.dispatcher.stale_task._check_stale_pending_tasks()

    agent.deliver_input.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_stale_pending_teammate_skips_check():
    """Only the leader should self-prompt about pending tasks."""
    agent = _make_teammate()
    agent._state.team_member = None
    stale = _make_pending_task("p-5", updated_at=0)
    _set_idle(agent, 700)

    agent._configurator.task_manager = MagicMock()
    agent._configurator.task_manager.list_tasks = AsyncMock(return_value=[stale])
    agent.deliver_input = AsyncMock()

    await agent._coordination.dispatcher.stale_task._check_stale_pending_tasks()

    agent._configurator.task_manager.list_tasks.assert_not_called()
    agent.deliver_input.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_refresh_idle_baseline_prevents_false_stall_after_resume():
    """Resuming a team must not bill the pause window as idle time.

    A member already idle when the team paused keeps its idle stamp while the
    monotonic clock runs through the entire pause, and — having no suspended
    round to resume — never re-enters IDLE to re-stamp itself. ``kernel.start``
    re-bases the clock, so the first poll after resume measures a fresh idle
    span instead of the whole pause (F_65).
    """
    agent = _make_leader()
    own_task = _make_claimed_task("task-8", assignee="leader-1", updated_at=0)
    # Idle since long before the pause: without a re-base this reads as a
    # two-hour stall the instant polling comes back.
    _set_idle(agent, 7200)

    agent._configurator.task_manager = MagicMock()
    agent._configurator.task_manager.list_tasks = AsyncMock(return_value=[own_task])
    agent.deliver_input = AsyncMock()

    agent.refresh_idle_baseline()

    assert agent.idle_seconds() < 1
    await agent._coordination.dispatcher.stale_task._check_stale_claimed_tasks()
    agent.deliver_input.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_refresh_idle_baseline_leaves_a_busy_member_alone():
    """A member paused mid-round has no idle clock; re-basing must not start one."""
    agent = _make_leader()
    _set_busy(agent)

    agent.refresh_idle_baseline()

    assert agent._state.idle_since is None
    assert agent.idle_seconds() is None


@pytest.mark.asyncio
@pytest.mark.level1
async def test_team_cleaned_event_shuts_down_teammate():
    """A teammate receiving TEAM_CLEANED must call shutdown_self exactly once."""
    agent = _make_teammate()
    agent._state.team_member = None
    agent.shutdown_self = AsyncMock()

    event = EventMessage.from_event(TeamCleanedEvent(team_name="test-team"))
    await _dispatch(agent, event)

    agent.shutdown_self.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_team_cleaned_event_ignored_by_leader():
    """A leader must NEVER shutdown_self from its own CLEANED event.

    A persistent leader has to survive clean_team to accept the next
    interaction; a temporary leader's teardown is driven by the natural
    _finalize_round path instead.
    """
    agent = _make_leader()
    agent.shutdown_self = AsyncMock()

    event = EventMessage.from_event(TeamCleanedEvent(team_name="test-team"))
    await _dispatch(agent, event)

    agent.shutdown_self.assert_not_called()


def _make_member_status_handler(
    lifecycle: str,
    members: list[SimpleNamespace],
) -> tuple[MagicMock, MemberHandler]:
    backend = MagicMock()
    backend.list_members = AsyncMock(return_value=members)
    backend.clean_team = AsyncMock(return_value=True)
    handler = MemberHandler(
        host=SimpleNamespace(),
        blueprint=SimpleNamespace(
            role=TeamRole.LEADER,
            lifecycle=lifecycle,
            member_name="leader-1",
        ),
        infra=TeamInfra(team_backend=backend),
        poll_ctrl=SimpleNamespace(),
    )
    return backend, handler


class _FakeExternalRuntime(CliRuntimeBase):
    """External runtime that records what it would have sent to the CLI."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.sent: list[str] = []
        self.send_error: Exception | None = None

    async def _send_raw(self, text: str, *, immediate: bool = False) -> Any:
        """Record the outgoing message instead of driving a CLI."""
        if self.send_error is not None:
            raise self.send_error
        self.sent.append(text)
        return None

    async def _drive(self, inputs: dict[str, Any]) -> AsyncIterator[Any]:
        """Yield no chunks."""
        if False:
            yield inputs

    async def steer(self, content: str) -> None:
        """Accept a steer no-op."""
        return None

    async def follow_up(self, content: str) -> None:
        """Accept a follow-up no-op."""
        return None

    async def _abort_turn(self) -> None:
        """Abort no-op."""
        return None

    async def aclose(self) -> None:
        """Close no-op."""
        return None


class _StubMemberSession:
    """Member AgentSession stand-in holding the delivery baseline."""

    def __init__(self) -> None:
        self.state: dict = {}

    def get_state(self, key: str | None = None) -> Any:
        """Read one key out of the session state."""
        if key is None:
            return dict(self.state)
        return self.state.get(key)

    def update_state(self, data: dict) -> None:
        """Shallow-merge into the session state."""
        self.state.update(data)

    async def commit(self) -> None:
        """Flushing is a no-op for the stub."""
        return None


def _external_backend() -> MagicMock:
    """Backend serving one team row and two peers of ``claude-1``."""
    backend = MagicMock()
    backend.team_name = "test-team"
    backend.get_team_updated_at = AsyncMock(return_value=1)
    backend.get_members_max_updated_at = AsyncMock(return_value=1)
    backend.get_member = AsyncMock(
        return_value=SimpleNamespace(
            member_name="claude-1",
            display_name="Claude One",
            desc="",
            role=TeamRole.TEAMMATE.value,
        )
    )
    backend.get_team_info = AsyncMock(
        return_value=SimpleNamespace(
            team_name="test-team",
            display_name="Test Team",
            desc="Build a useful thing",
        )
    )
    backend.list_members = AsyncMock(
        return_value=[
            SimpleNamespace(
                member_name="reviewer-1",
                display_name="Reviewer",
                desc="Reviews changes",
                role=TeamRole.TEAMMATE.value,
            ),
        ]
    )
    return backend


def _external_runtime(backend: MagicMock) -> _FakeExternalRuntime:
    """Build a CLI runtime wired to a tracker over ``backend``."""
    runtime = _FakeExternalRuntime(
        member_name="claude-1",
        member_agent_id="test-team_claude-1",
        team_context_tracker=TeamContextTracker(
            team_backend=backend,
            member_name="claude-1",
            role=TeamRole.TEAMMATE,
            language="cn",
        ),
    )
    runtime._member_session = _StubMemberSession()
    return runtime


def _make_external_member_context_handler(
    *,
    harness: Any,
    backend: MagicMock | None = None,
) -> tuple[MagicMock, SimpleNamespace, MemberHandler]:
    backend = backend if backend is not None else _external_backend()
    host = SimpleNamespace(
        harness=harness,
        deliver_input=AsyncMock(),
        cancel_agent=AsyncMock(),
        shutdown_self=AsyncMock(),
    )
    handler = MemberHandler(
        host=host,
        blueprint=SimpleNamespace(
            role=TeamRole.TEAMMATE,
            lifecycle="persistent",
            member_name="claude-1",
            language="cn",
            spec=SimpleNamespace(expose_human_agents_to_teammates=False),
        ),
        infra=TeamInfra(team_backend=backend),
        poll_ctrl=SimpleNamespace(),
    )
    return backend, host, handler


@pytest.mark.asyncio
@pytest.mark.level1
async def test_external_member_receives_team_context_on_roster_event():
    """A roster event pushes pending team state as its own CLI message."""
    backend = _external_backend()
    runtime = _external_runtime(backend)
    _, host, handler = _make_external_member_context_handler(harness=runtime, backend=backend)
    event = EventMessage.from_event(MemberSpawnedEvent(team_name="test-team", member_name="reviewer-1"))

    await handler.on_member_event(event)

    backend.get_team_info.assert_awaited_once_with()
    backend.list_members.assert_awaited_once_with()
    assert len(runtime.sent) == 1
    content = runtime.sent[0]
    assert "<team-context>" in content
    assert '<team-event kind="roster">' in content
    assert "test-team" in content
    assert "reviewer-1" in content
    assert "member_name=claude-1" not in content
    # The announcement rides its own message, not the round-driving path.
    host.deliver_input.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_external_member_announces_only_what_is_new():
    """A second roster event with nothing new sends nothing at all."""
    runtime = _external_runtime(_external_backend())
    _, _, handler = _make_external_member_context_handler(harness=runtime, backend=None)
    event = EventMessage.from_event(MemberSpawnedEvent(team_name="test-team", member_name="reviewer-1"))

    await handler.on_member_event(event)
    await handler.on_member_event(event)

    assert len(runtime.sent) == 1


@pytest.mark.asyncio
@pytest.mark.level1
async def test_external_member_skips_team_context_after_runtime_stops():
    """Roster refresh events after shutdown must not touch a stopped runtime."""
    backend = _external_backend()
    runtime = _external_runtime(backend)
    await runtime.stop()
    _, host, handler = _make_external_member_context_handler(harness=runtime, backend=backend)
    event = EventMessage.from_event(
        MemberShutdownEvent(
            team_name="test-team",
            member_name="reviewer-1",
            force=False,
        )
    )

    await handler.on_member_event(event)

    backend.get_team_info.assert_not_awaited()
    backend.list_members.assert_not_awaited()
    assert runtime.sent == []


@pytest.mark.asyncio
@pytest.mark.level1
async def test_external_member_context_refresh_survives_delivery_failure():
    """A failed announcement is non-fatal, and the state stays pending."""
    backend = _external_backend()
    runtime = _external_runtime(backend)
    runtime.send_error = BrokenPipeError("channel closed")
    _, _, handler = _make_external_member_context_handler(harness=runtime, backend=backend)
    event = EventMessage.from_event(MemberSpawnedEvent(team_name="test-team", member_name="reviewer-1"))

    await handler.on_member_event(event)

    backend.get_team_info.assert_awaited_once_with()
    assert runtime.sent == []
    # Baseline not advanced: the next attempt still has something to say.
    runtime.send_error = None
    await handler.on_member_event(event)
    assert len(runtime.sent) == 1


@pytest.mark.asyncio
@pytest.mark.level1
async def test_external_member_context_refresh_survives_build_failure():
    """A failed context build is non-fatal and never falls into peer shutdown."""
    backend = _external_backend()
    runtime = _external_runtime(backend)
    _, host, handler = _make_external_member_context_handler(harness=runtime, backend=backend)
    backend.get_team_updated_at.side_effect = RuntimeError("db unavailable")
    event = EventMessage.from_event(
        MemberShutdownEvent(
            team_name="test-team",
            member_name="reviewer-1",
            force=True,
        )
    )

    await handler.on_member_event(event)

    backend.get_team_info.assert_not_awaited()
    assert runtime.sent == []
    host.shutdown_self.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_native_member_does_not_receive_team_context_on_roster_event():
    """Native members get team state from their own rail, not from here."""
    backend, host, handler = _make_external_member_context_handler(harness=object())
    event = EventMessage.from_event(MemberSpawnedEvent(team_name="test-team", member_name="reviewer-1"))

    await handler.on_member_event(event)

    backend.get_team_info.assert_not_awaited()
    backend.list_members.assert_not_awaited()
    host.deliver_input.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_external_member_does_not_receive_team_context_for_own_status_event():
    """Own status events are lifecycle noise, not useful roster updates."""
    backend, host, handler = _make_external_member_context_handler(
        harness=_external_runtime(_external_backend()),
    )
    event = EventMessage.from_event(
        MemberStatusChangedEvent(
            team_name="test-team",
            member_name="claude-1",
            old_status=MemberStatus.UNSTARTED.value,
            new_status=MemberStatus.READY.value,
        )
    )

    await handler.on_member_event(event)

    backend.get_team_info.assert_not_awaited()
    backend.list_members.assert_not_awaited()
    host.deliver_input.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_external_member_does_not_receive_team_context_on_peer_status_event():
    """Peer status changes are too frequent to steer full roster context."""
    backend, host, handler = _make_external_member_context_handler(
        harness=_external_runtime(_external_backend()),
    )
    event = EventMessage.from_event(
        MemberStatusChangedEvent(
            team_name="test-team",
            member_name="reviewer-1",
            old_status=MemberStatus.UNSTARTED.value,
            new_status=MemberStatus.READY.value,
        )
    )

    await handler.on_member_event(event)

    backend.get_team_info.assert_not_awaited()
    backend.list_members.assert_not_awaited()
    host.deliver_input.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_external_member_cancel_self_does_not_steer_team_context():
    """Self-cancel remains a lifecycle action, not a team-context refresh."""
    _, host, handler = _make_external_member_context_handler(
        harness=_external_runtime(_external_backend()),
    )
    event = EventMessage.from_event(
        MemberCanceledEvent(
            team_name="test-team",
            member_name="claude-1",
        )
    )

    await handler.on_member_event(event)

    host.cancel_agent.assert_awaited_once_with()
    host.deliver_input.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_leader_auto_cleans_after_all_teammates_shutdown():
    """Teams should clean once every non-leader member is SHUTDOWN."""
    backend, handler = _make_member_status_handler(
        "temporary",
        [
            SimpleNamespace(member_name="leader-1", status=MemberStatus.READY.value),
            SimpleNamespace(member_name="dev-code", status=MemberStatus.SHUTDOWN.value),
            SimpleNamespace(member_name="code-reviewer", status=MemberStatus.SHUTDOWN.value),
        ],
    )

    event = EventMessage.from_event(
        MemberStatusChangedEvent(
            team_name="test-team",
            member_name="dev-code",
            old_status=MemberStatus.SHUTDOWN_REQUESTED.value,
            new_status=MemberStatus.SHUTDOWN.value,
        )
    )
    await handler.on_member_event(event)

    backend.clean_team.assert_awaited_once_with()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_persistent_leader_does_not_auto_clean_after_teammate_shutdown():
    """A partially shut down persistent team must not clean early."""
    backend, handler = _make_member_status_handler(
        "persistent",
        [
            SimpleNamespace(member_name="leader-1", status=MemberStatus.READY.value),
            SimpleNamespace(member_name="dev-code", status=MemberStatus.SHUTDOWN.value),
            SimpleNamespace(member_name="code-reviewer", status=MemberStatus.READY.value),
        ],
    )

    event = EventMessage.from_event(
        MemberStatusChangedEvent(
            team_name="test-team",
            member_name="dev-code",
            old_status=MemberStatus.SHUTDOWN_REQUESTED.value,
            new_status=MemberStatus.SHUTDOWN.value,
        )
    )
    await handler.on_member_event(event)

    backend.list_members.assert_awaited_once_with()
    backend.clean_team.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_persistent_leader_auto_cleans_after_all_teammates_shutdown():
    """A persistent team disband request should still clean once all members shut down."""
    backend, handler = _make_member_status_handler(
        "persistent",
        [
            SimpleNamespace(member_name="leader-1", status=MemberStatus.READY.value),
            SimpleNamespace(member_name="dev-code", status=MemberStatus.SHUTDOWN.value),
            SimpleNamespace(member_name="code-reviewer", status=MemberStatus.SHUTDOWN.value),
        ],
    )

    event = EventMessage.from_event(
        MemberStatusChangedEvent(
            team_name="test-team",
            member_name="code-reviewer",
            old_status=MemberStatus.SHUTDOWN_REQUESTED.value,
            new_status=MemberStatus.SHUTDOWN.value,
        )
    )
    await handler.on_member_event(event)

    backend.clean_team.assert_awaited_once_with()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_shutdown_self_cancels_running_round_and_closes_stream():
    """shutdown_self drives the cooperative cancel path and unblocks stream().

    The controller's ``cooperative_cancel`` forwards a graceful abort to the
    runtime; shutdown then closes the stream so the member's stream loop breaks
    on the None sentinel. (The abort→native forwarding is covered in
    test_stream_controller.)
    """
    agent = _make_teammate()
    agent._state.team_member = None
    agent._stream_controller.stream_queue = asyncio.Queue()

    cancel_calls: list[bool] = []

    async def _coop_cancel(*, terminal: bool = False) -> None:
        cancel_calls.append(terminal)

    agent._stream_controller.cooperative_cancel = _coop_cancel

    await agent.shutdown_self()

    assert cancel_calls == [True], "shutdown must close interrupt admission terminally"
    sentinel = await agent._stream_controller.stream_queue.get()
    assert sentinel is None


@pytest.mark.asyncio
@pytest.mark.level1
async def test_teammate_round_completion_wakes_mailbox_after_interrupt_clears():
    """Deferred mailbox messages should be retried immediately after interrupt clears."""
    agent = _make_teammate()
    # _make_teammate wires a real TeamBackend (with a default sqlite DB path)
    # during configure(). _update_status would then hit the DB on BUSY/READY
    # transitions -- skip it by detaching the team_member handle for this unit
    # test, which is scoped to the mailbox-wake behavior in _run_one_round.
    agent._state.team_member = None
    agent.coordination_loop.enqueue = AsyncMock()
    agent._stream_controller.has_pending_interrupt = lambda: False

    # Round chain settled to IDLE: the controller's idle-settle hook wakes the
    # mailbox (re-poll) once the interrupt is cleared. Drive it directly rather
    # than the obsolete _run_one_round loop.
    await agent._stream_controller._on_idle_settled()

    agent.coordination_loop.enqueue.assert_awaited_once()
    event = agent.coordination_loop.enqueue.await_args.args[0]
    assert event.event_type == InnerEventType.POLL_MAILBOX


def _stub_coordination_for_invoke(agent: TeamAgent) -> None:
    """Stub the coordination seams so invoke/stream run without a real round.

    ``start`` / ``finalize_round`` are no-ops; ``enqueue_user_input`` is a
    spy; ``enqueue_initial_mailbox_poll`` closes the stream so the
    consume loop terminates on the None sentinel.
    """
    agent._coordination.start = AsyncMock()
    agent._coordination.finalize_round = AsyncMock()
    agent._coordination.enqueue_user_input = AsyncMock()

    async def _close_stream() -> None:
        await agent._stream_controller.stream_queue.put(None)

    agent._coordination.enqueue_initial_mailbox_poll = AsyncMock(side_effect=_close_stream)


@pytest.mark.asyncio
@pytest.mark.level0
async def test_invoke_skips_first_round_when_query_empty():
    """An empty query must not drive a first round (no enqueue_user_input).

    Spawn / recover / resume with no input come up, subscribe, and idle —
    the mailbox poll still runs and delivers only real pending messages.
    """
    agent = _make_teammate()
    _stub_coordination_for_invoke(agent)

    await agent.invoke({"query": ""})

    agent._coordination.enqueue_user_input.assert_not_awaited()
    agent._coordination.enqueue_initial_mailbox_poll.assert_awaited_once()
    assert agent.pending_user_query == ""


@pytest.mark.asyncio
@pytest.mark.level0
async def test_invoke_drives_first_round_when_query_present():
    """A genuine first-start instruction drives the first round."""
    agent = _make_teammate()
    _stub_coordination_for_invoke(agent)

    await agent.invoke({"query": "do the work"})

    agent._coordination.enqueue_user_input.assert_awaited_once()
    agent._coordination.enqueue_initial_mailbox_poll.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_invoke_normalizes_none_query_to_empty():
    """A present-but-None query normalizes to "" and skips the first round."""
    agent = _make_teammate()
    _stub_coordination_for_invoke(agent)

    await agent.invoke({"query": None})

    agent._coordination.enqueue_user_input.assert_not_awaited()
    assert agent.pending_user_query == ""


@pytest.mark.asyncio
@pytest.mark.level0
async def test_stream_skips_first_round_when_query_empty():
    """The streaming path applies the same empty-query gate as invoke."""
    agent = _make_teammate()
    _stub_coordination_for_invoke(agent)

    chunks = [chunk async for chunk in agent.stream({"query": ""})]

    assert chunks == []
    agent._coordination.enqueue_user_input.assert_not_awaited()
    agent._coordination.enqueue_initial_mailbox_poll.assert_awaited_once()


@pytest.mark.level0
def test_streaming_session_id_reads_from_contextvar():
    """Regression: StreamController must read session_id from the
    agent_teams contextvar (the single source of truth), not a stale local
    field. Previously a separate cached field on the state was the read
    source, which silently fell out of sync with the contextvar that tools
    were already consuming.
    """
    from openjiuwen.agent_teams.context import (
        reset_session_id,
        set_session_id,
    )

    agent = _make_leader()
    # Force a known-clean baseline. Sibling tests can leave the contextvar
    # populated (e.g. ``TeamAgent.recover_from_session`` writes the
    # contextvar without taking a Token), so we cannot assume "" here.
    baseline = set_session_id("")
    try:
        assert agent.session_id is None

        token = set_session_id("sess-xyz")
        try:
            assert agent.session_id == "sess-xyz"
        finally:
            reset_session_id(token)
    finally:
        reset_session_id(baseline)


def _wire_completion_handler(agent: TeamAgent, snapshot_result):
    """Point the team_completion handler at a stub backend + messager.

    ``snapshot_result`` is forwarded to ``is_team_completed``: pass a
    ``TeamCompletionSnapshot`` (or ``None``) for a fixed return, or a list
    for a per-call ``side_effect``. Returns the captured messager mock.
    """
    handler = agent._coordination.dispatcher.team_completion
    backend = MagicMock()
    backend.team_name = "test-team"
    if isinstance(snapshot_result, list):
        backend.is_team_completed = AsyncMock(side_effect=snapshot_result)
    else:
        backend.is_team_completed = AsyncMock(return_value=snapshot_result)
    messager = AsyncMock()
    handler._infra.team_backend = backend
    handler._infra.messager = messager
    agent.finalize_non_contributing_worktrees = AsyncMock()
    agent._is_agent_running = lambda: False
    return messager


@pytest.mark.level0
def test_dispatcher_registers_team_completion_handler():
    """EventDispatcher exposes team_completion and registers its event keys."""
    agent = _make_leader()
    handler = agent._coordination.dispatcher.team_completion
    assert handler is not None
    callbacks = handler.get_callbacks()
    assert InnerEventType.POLL_TASK.value in callbacks
    assert TeamEvent.TASK_LIST_DRAINED in callbacks
    assert TeamEvent.TEAM_COMPLETED in callbacks


@pytest.mark.asyncio
@pytest.mark.level0
async def test_team_completion_emits_on_idle_leader_when_complete():
    """An idle leader emits TEAM_COMPLETED once the backend reports completion."""
    agent = _make_leader()
    snapshot = TeamCompletionSnapshot(member_count=2, task_count=3)
    messager = _wire_completion_handler(agent, snapshot)

    event = InnerEventMessage(event_type=InnerEventType.POLL_TASK, payload={})
    await agent._coordination.dispatcher.team_completion.on_poll_task(event)

    messager.publish.assert_awaited_once()
    published = messager.publish.await_args.kwargs["message"]
    assert published.event_type == TeamEvent.TEAM_COMPLETED
    assert published.payload["member_count"] == 2
    assert published.payload["task_count"] == 3
    agent.finalize_non_contributing_worktrees.assert_awaited_once_with()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_team_completion_not_re_emitted_on_repeated_tick():
    """A still-completed team does not re-emit TEAM_COMPLETED on the next tick."""
    agent = _make_leader()
    snapshot = TeamCompletionSnapshot(member_count=1, task_count=1)
    messager = _wire_completion_handler(agent, snapshot)

    event = InnerEventMessage(event_type=InnerEventType.POLL_TASK, payload={})
    await agent._coordination.dispatcher.team_completion.on_poll_task(event)
    await agent._coordination.dispatcher.team_completion.on_poll_task(event)

    assert messager.publish.await_count == 1


@pytest.mark.asyncio
@pytest.mark.level1
async def test_team_completion_re_arms_after_falling_edge():
    """Leaving and re-entering the completed state emits TEAM_COMPLETED again."""
    agent = _make_leader()
    snapshot = TeamCompletionSnapshot(member_count=1, task_count=1)
    messager = _wire_completion_handler(agent, [snapshot, None, snapshot])

    event = InnerEventMessage(event_type=InnerEventType.POLL_TASK, payload={})
    await agent._coordination.dispatcher.team_completion.on_poll_task(event)
    await agent._coordination.dispatcher.team_completion.on_poll_task(event)
    await agent._coordination.dispatcher.team_completion.on_poll_task(event)

    assert messager.publish.await_count == 2


@pytest.mark.asyncio
@pytest.mark.level1
async def test_team_completion_never_emits_for_teammate():
    """Only the leader owns the team-level conclusion; a teammate never emits."""
    agent = _make_teammate()
    agent._state.team_member = None
    snapshot = TeamCompletionSnapshot(member_count=1, task_count=1)
    messager = _wire_completion_handler(agent, snapshot)

    event = InnerEventMessage(event_type=InnerEventType.POLL_TASK, payload={})
    await agent._coordination.dispatcher.team_completion.on_poll_task(event)

    messager.publish.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_team_completion_skipped_when_round_in_flight():
    """A leader mid-round must not emit — its own status is BUSY anyway."""
    agent = _make_leader()
    snapshot = TeamCompletionSnapshot(member_count=1, task_count=1)
    messager = _wire_completion_handler(agent, snapshot)

    # A live round is signalled by the runtime phase (RUNNING) surfaced through
    # is_agent_running; the handler short-circuits before any completion check.
    agent._is_agent_running = lambda: True

    event = InnerEventMessage(event_type=InnerEventType.POLL_TASK, payload={})
    await agent._coordination.dispatcher.team_completion.on_poll_task(event)

    messager.publish.assert_not_awaited()
    agent._coordination.dispatcher.team_completion._infra.team_backend.is_team_completed.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_team_completion_skipped_when_interrupt_pending():
    """A pending interrupt is idle at the harness layer but must keep the stream open."""
    from openjiuwen.agent_teams.agent.coordination.handlers.team_completion import TeamCompletionHandler

    host = MagicMock()
    host.has_in_flight_round.return_value = False
    host.is_agent_running.return_value = False
    host.has_pending_interrupt.return_value = True
    host.conclude_completed_round = AsyncMock()
    blueprint = MagicMock()
    blueprint.role = TeamRole.LEADER
    blueprint.lifecycle = "persistent"
    backend = MagicMock()
    backend.team_name = "test-team"
    backend.is_team_completed = AsyncMock(return_value=TeamCompletionSnapshot(member_count=1, task_count=1))
    infra = MagicMock()
    infra.team_backend = backend
    infra.messager = AsyncMock()
    handler = TeamCompletionHandler(host, blueprint, infra, MagicMock())

    event = InnerEventMessage(event_type=InnerEventType.POLL_TASK, payload={})
    await handler.on_poll_task(event)

    infra.messager.publish.assert_not_awaited()
    backend.is_team_completed.assert_not_awaited()
    host.conclude_completed_round.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_team_completion_consumers_accept_their_events():
    """on_task_list_drained / on_team_completed decode their payloads cleanly.

    With no completion callbacks registered (the default), on_task_list_drained
    is log-only and must not raise.
    """
    agent = _make_leader()
    handler = agent._coordination.dispatcher.team_completion

    drained = EventMessage.from_event(TaskListDrainedEvent(team_name="test-team", task_count=4))
    completed = EventMessage.from_event(TeamCompletedEvent(team_name="test-team", member_count=2, task_count=4))

    await handler.on_task_list_drained(drained)
    await handler.on_team_completed(completed)


@pytest.mark.asyncio
@pytest.mark.level1
async def test_drained_fires_registered_completion_callbacks():
    """on_task_list_drained fires every registered completion callback."""
    agent = _make_leader()
    handler = agent._coordination.dispatcher.team_completion
    callback = AsyncMock()
    handler.register_completion_callback(callback)

    drained = EventMessage.from_event(TaskListDrainedEvent(team_name="test-team", task_count=2))
    await handler.on_task_list_drained(drained)

    callback.assert_awaited_once_with()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_drained_callback_failure_is_isolated():
    """One failing completion callback does not skip the others."""
    agent = _make_leader()
    handler = agent._coordination.dispatcher.team_completion
    failing = AsyncMock(side_effect=RuntimeError("boom"))
    healthy = AsyncMock()
    handler.register_completion_callback(failing)
    handler.register_completion_callback(healthy)

    drained = EventMessage.from_event(TaskListDrainedEvent(team_name="test-team", task_count=1))
    await handler.on_task_list_drained(drained)

    failing.assert_awaited_once()
    healthy.assert_awaited_once()


def _completion_handler(*, lifecycle: str = "persistent"):
    from openjiuwen.agent_teams.agent.coordination.handlers.team_completion import TeamCompletionHandler

    host = MagicMock()
    host.has_in_flight_round.return_value = False
    host.is_agent_running.return_value = False
    host.has_pending_interrupt.return_value = False
    host.conclude_completed_round = AsyncMock()
    blueprint = MagicMock()
    blueprint.role = TeamRole.LEADER
    blueprint.lifecycle = lifecycle
    blueprint.team_spec = None
    backend = MagicMock()
    backend.team_name = "test-team"
    backend.is_team_completed = AsyncMock(return_value=TeamCompletionSnapshot(member_count=2, task_count=3))
    infra = MagicMock()
    infra.team_backend = backend
    infra.messager = AsyncMock()
    return TeamCompletionHandler(host, blueprint, infra, MagicMock())


@pytest.mark.asyncio
@pytest.mark.level1
async def test_team_accepted_callback_runs_before_conclude_and_not_on_drain():
    """Acceptance callbacks fire on the poll rising edge, ahead of pause."""
    handler = _completion_handler()
    order: list[str] = []
    drain = AsyncMock()

    async def accepted() -> None:
        order.append("accepted")

    async def conclude(member_count: int, task_count: int) -> None:
        del member_count, task_count
        order.append("conclude")

    handler._lifecycle.conclude_completed_round = conclude
    handler.register_completion_callback(drain)
    handler.register_team_completed_callback(accepted)

    event = InnerEventMessage(event_type=InnerEventType.POLL_TASK, payload={})
    await handler.on_poll_task(event)
    await handler.on_poll_task(event)

    drain.assert_not_awaited()
    assert order == ["accepted", "conclude"]
    assert handler._team_completed_emitted is True


@pytest.mark.asyncio
@pytest.mark.level1
async def test_team_accepted_callback_failure_still_concludes():
    """A failing acceptance callback does not block pause or re-enter the edge."""
    handler = _completion_handler()
    order: list[str] = []

    async def failing() -> None:
        order.append("fail")
        raise RuntimeError("boom")

    async def conclude(member_count: int, task_count: int) -> None:
        del member_count, task_count
        order.append("conclude")

    handler._lifecycle.conclude_completed_round = conclude
    handler.register_team_completed_callback(failing)

    event = InnerEventMessage(event_type=InnerEventType.POLL_TASK, payload={})
    await handler.on_poll_task(event)
    await handler.on_poll_task(event)

    assert order == ["fail", "conclude"]
    assert handler._team_completed_emitted is True


@pytest.mark.asyncio
@pytest.mark.level1
async def test_register_team_completion_callbacks_wires_skill_rail():
    """_register_team_completion_callbacks extracts mounted rails and registers them."""
    agent = _make_leader()
    handler = agent._coordination.dispatcher.team_completion
    handler._completion_callbacks.clear()

    skill_rail = MagicMock(name="TeamSkillRail")
    skill_rail.notify_team_completed = AsyncMock()
    agent._configurator.harness.find_rails = MagicMock(return_value=[skill_rail])

    agent._register_team_completion_callbacks()

    assert skill_rail.notify_team_completed in handler._completion_callbacks


# ------------------------------------------------------------------
# Regression: TASK_COMPLETED must reach leader even when busy
# ------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.level0
async def test_task_completed_nudges_leader_with_all_done_when_idle():
    """When the last task completes and the leader is idle, the
    "all tasks done" summary prompt is delivered via _start_agent."""
    agent = _make_leader()
    completed_task = MagicMock()
    completed_task.task_id = "task-5"
    completed_task.title = "Final task"
    completed_task.content = "Done"
    completed_task.status = "completed"
    completed_task.assignee = "member-5"

    agent._configurator.task_manager = MagicMock()
    agent._configurator.task_manager.list_tasks = AsyncMock(return_value=[completed_task])
    agent._is_agent_running = lambda: False
    agent.deliver_input = AsyncMock()

    event = EventMessage.from_event(
        TaskCompletedEvent(
            team_name="test-team",
            task_id="task-5",
        )
    )
    await agent._coordination.dispatcher.task_board.on_task_board_event(event)

    # Leader idle → the "all done" summary prompt is delivered.
    agent.deliver_input.assert_awaited_once()
    content = agent.deliver_input.await_args.args[0]
    assert "完成" in content or "complete" in content.lower()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_task_completed_nudges_leader_via_steer_when_busy():
    """When the last task completes and the leader is busy, the
    "all tasks done" summary prompt is delivered via steer instead of
    being silently dropped.

    Regression guard: previously ``on_task_board_event`` returned early
    when ``has_in_flight_round()`` was True, causing the summary prompt
    to never reach the leader.  The fix delegates queuing to
    ``deliver_input`` which uses steer / pending_inputs internally.
    """
    agent = _make_leader()
    completed_task = MagicMock()
    completed_task.task_id = "task-5"
    completed_task.title = "Final task"
    completed_task.content = "Done"
    completed_task.status = "completed"
    completed_task.assignee = "member-5"

    agent._configurator.task_manager = MagicMock()
    agent._configurator.task_manager.list_tasks = AsyncMock(return_value=[completed_task])

    # Simulate leader busy (agent running)
    agent._is_agent_running = lambda: True
    agent._has_in_flight_round = lambda: True
    agent.deliver_input = AsyncMock()

    event = EventMessage.from_event(
        TaskCompletedEvent(
            team_name="test-team",
            task_id="task-5",
        )
    )
    await agent._coordination.dispatcher.task_board.on_task_board_event(event)

    # Leader busy → the "all done" summary prompt is still delivered (the
    # supervisor steers it into the running round, not silently dropped).
    agent.deliver_input.assert_awaited_once()
    content = agent.deliver_input.await_args.args[0]
    assert "完成" in content or "complete" in content.lower()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_task_completed_with_incomplete_tasks_nudges_leader_board():
    """When a task completes but others remain incomplete, the leader
    receives the task board overview (not the "all done" prompt)."""
    agent = _make_leader()
    completed_task = MagicMock()
    completed_task.task_id = "task-1"
    completed_task.title = "Done task"
    completed_task.content = "Finished"
    completed_task.status = "completed"
    completed_task.assignee = "member-1"

    incomplete_task = MagicMock()
    incomplete_task.task_id = "task-2"
    incomplete_task.title = "Pending task"
    incomplete_task.content = "In progress"
    incomplete_task.status = "in_progress"
    incomplete_task.assignee = "member-2"
    incomplete_task.updated_at = 1_700_000_000_000

    agent._configurator.task_manager = MagicMock()
    agent._configurator.task_manager.list_tasks = AsyncMock(
        return_value=[completed_task, incomplete_task]
    )
    agent._is_agent_running = lambda: False
    agent.deliver_input = AsyncMock()

    event = EventMessage.from_event(
        TaskCompletedEvent(
            team_name="test-team",
            task_id="task-1",
        )
    )
    await agent._coordination.dispatcher.task_board.on_task_board_event(event)

    # Not all done → leader gets the task board overview
    agent.deliver_input.assert_awaited_once()
    content = agent.deliver_input.await_args.args[0]
    assert "task-2" in content
    # Should NOT contain the "all done" summary prompt
    assert "完成" not in content or "task" in content.lower()


# ------------------------------------------------------------------
# Teammate idle nudge is gated on claimable-set growth
# ------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.level0
async def test_teammate_nudged_on_task_created():
    """A brand-new pending task grows the claimable set, so an idle
    teammate is nudged to re-evaluate the board."""
    agent = _make_teammate()
    claimable = MagicMock()
    claimable.task_id = "task-9"
    claimable.title = "Fresh work"
    claimable.content = "Do it"
    claimable.status = "pending"
    claimable.assignee = None
    claimable.updated_at = 1_700_000_000_000

    agent._configurator.task_manager = MagicMock()
    agent._configurator.task_manager.list_tasks = AsyncMock(return_value=[claimable])
    agent._is_agent_running = lambda: False
    agent.deliver_input = AsyncMock()

    event = EventMessage.from_event(
        TaskCreatedEvent(team_name="test-team", task_id="task-9", status="pending")
    )
    await agent._coordination.dispatcher.task_board.on_task_board_event(event)

    agent._configurator.task_manager.list_tasks.assert_awaited_once_with()
    agent.deliver_input.assert_awaited_once()
    assert "task-9" in agent.deliver_input.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.level0
async def test_teammate_nudged_on_task_unblocked():
    """A task whose dependencies clear flips to pending and grows the
    claimable set, so an idle teammate is nudged."""
    agent = _make_teammate()
    unblocked = MagicMock()
    unblocked.task_id = "task-11"
    unblocked.title = "Now ready"
    unblocked.content = "Was blocked"
    unblocked.status = "pending"
    unblocked.assignee = None
    unblocked.updated_at = 1_700_000_000_000

    agent._configurator.task_manager = MagicMock()
    agent._configurator.task_manager.list_tasks = AsyncMock(return_value=[unblocked])
    agent._is_agent_running = lambda: False
    agent.deliver_input = AsyncMock()

    event = EventMessage.from_event(
        TaskUnblockedEvent(team_name="test-team", task_id="task-11")
    )
    await agent._coordination.dispatcher.task_board.on_task_board_event(event)

    agent._configurator.task_manager.list_tasks.assert_awaited_once_with()
    agent.deliver_input.assert_awaited_once()
    assert "task-11" in agent.deliver_input.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.level0
async def test_teammate_skips_nudge_on_task_updated():
    """TASK_UPDATED only edits an existing task; it does not grow the
    claimable set, so an idle teammate is not woken — no board survey,
    no deliver_input."""
    agent = _make_teammate()
    agent._configurator.task_manager = MagicMock()
    agent._configurator.task_manager.list_tasks = AsyncMock(return_value=[])
    agent._is_agent_running = lambda: False
    agent.deliver_input = AsyncMock()

    event = EventMessage.from_event(
        TaskUpdatedEvent(team_name="test-team", task_id="task-9")
    )
    await agent._coordination.dispatcher.task_board.on_task_board_event(event)

    agent._configurator.task_manager.list_tasks.assert_not_awaited()
    agent.deliver_input.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_teammate_skips_nudge_on_task_completed():
    """A teammate is not woken when someone else completes a task — it
    shrinks, not grows, the claimable set."""
    agent = _make_teammate()
    agent._configurator.task_manager = MagicMock()
    agent._configurator.task_manager.list_tasks = AsyncMock(return_value=[])
    agent._is_agent_running = lambda: False
    agent.deliver_input = AsyncMock()

    event = EventMessage.from_event(
        TaskCompletedEvent(team_name="test-team", task_id="task-9")
    )
    await agent._coordination.dispatcher.task_board.on_task_board_event(event)

    agent._configurator.task_manager.list_tasks.assert_not_awaited()
    agent.deliver_input.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_teammate_nudged_on_task_released():
    """A reset task re-enters the claimable pool, so an idle teammate is
    nudged by TASK_RELEASED to pick it up."""
    agent = _make_teammate()
    released = MagicMock()
    released.task_id = "task-13"
    released.title = "Freed work"
    released.content = "Was someone else's"
    released.status = "pending"
    released.assignee = None
    released.updated_at = 1_700_000_000_000

    agent._configurator.task_manager = MagicMock()
    agent._configurator.task_manager.list_tasks = AsyncMock(return_value=[released])
    agent._is_agent_running = lambda: False
    agent.deliver_input = AsyncMock()

    event = EventMessage.from_event(
        TaskReleasedEvent(team_name="test-team", task_id="task-13")
    )
    await agent._coordination.dispatcher.task_board.on_task_board_event(event)

    agent._configurator.task_manager.list_tasks.assert_awaited_once_with()
    agent.deliver_input.assert_awaited_once()
    assert "task-13" in agent.deliver_input.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.level0
async def test_teammate_board_shows_only_claimable_tasks():
    """The teammate nudge surfaces only claimable (pending + unassigned)
    tasks — claimed / in-flight tasks owned by others are excluded."""
    agent = _make_teammate()
    claimable = MagicMock()
    claimable.task_id = "task-free"
    claimable.title = "Open work"
    claimable.content = "Grab me"
    claimable.status = "pending"
    claimable.assignee = None
    claimable.updated_at = 1_700_000_000_000

    others = MagicMock()
    others.task_id = "task-busy"
    others.title = "Someone's work"
    others.content = "In progress"
    others.status = "in_progress"
    others.assignee = "dev-2"
    others.updated_at = 1_700_000_000_000

    agent._configurator.task_manager = MagicMock()
    agent._configurator.task_manager.list_tasks = AsyncMock(return_value=[claimable, others])
    agent._is_agent_running = lambda: False
    agent.deliver_input = AsyncMock()

    event = EventMessage.from_event(
        TaskCreatedEvent(team_name="test-team", task_id="task-free", status="pending")
    )
    await agent._coordination.dispatcher.task_board.on_task_board_event(event)

    agent.deliver_input.assert_awaited_once()
    content = agent.deliver_input.await_args.args[0]
    assert "task-free" in content
    assert "task-busy" not in content


@pytest.mark.asyncio
@pytest.mark.level1
async def test_teammate_skips_nudge_when_no_claimable_task():
    """Even on a claimable-growth event, a teammate is not woken when no
    task is actually claimable (e.g. the new task was already taken)."""
    agent = _make_teammate()
    claimed = MagicMock()
    claimed.task_id = "task-gone"
    claimed.title = "Taken"
    claimed.content = "Already claimed"
    claimed.status = "in_progress"
    claimed.assignee = "dev-2"
    claimed.updated_at = 1_700_000_000_000

    agent._configurator.task_manager = MagicMock()
    agent._configurator.task_manager.list_tasks = AsyncMock(return_value=[claimed])
    agent._is_agent_running = lambda: False
    agent.deliver_input = AsyncMock()

    event = EventMessage.from_event(
        TaskCreatedEvent(team_name="test-team", task_id="task-gone", status="pending")
    )
    await agent._coordination.dispatcher.task_board.on_task_board_event(event)

    agent.deliver_input.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_leader_nudged_on_task_updated_despite_filter():
    """The teammate nudge filter must not touch the leader: a leader
    still re-surveys the board on TASK_UPDATED."""
    agent = _make_leader()
    incomplete = MagicMock()
    incomplete.task_id = "task-3"
    incomplete.title = "Ongoing"
    incomplete.content = "Work"
    incomplete.status = "in_progress"
    incomplete.assignee = "dev-1"
    incomplete.updated_at = 1_700_000_000_000

    agent._configurator.task_manager = MagicMock()
    agent._configurator.task_manager.list_tasks = AsyncMock(return_value=[incomplete])
    agent._is_agent_running = lambda: False
    agent.deliver_input = AsyncMock()

    event = EventMessage.from_event(
        TaskUpdatedEvent(team_name="test-team", task_id="task-3")
    )
    await agent._coordination.dispatcher.task_board.on_task_board_event(event)

    agent._configurator.task_manager.list_tasks.assert_awaited_once_with()
    agent.deliver_input.assert_awaited_once()
    assert "task-3" in agent.deliver_input.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.level0
async def test_persistent_completion_closes_leader_stream():
    """A completed persistent team emits a completion marker then closes the stream."""
    agent = _make_leader(lifecycle="persistent")
    snapshot = TeamCompletionSnapshot(member_count=2, task_count=3)
    _wire_completion_handler(agent, snapshot)
    agent._stream_controller.stream_queue = asyncio.Queue()

    event = InnerEventMessage(event_type=InnerEventType.POLL_TASK, payload={})
    await agent._coordination.dispatcher.team_completion.on_poll_task(event)

    marker = agent._stream_controller.stream_queue.get_nowait()
    assert marker.payload["event_type"] == "team.completed"
    assert marker.payload["member_count"] == 2
    assert marker.payload["task_count"] == 3
    assert agent._stream_controller.stream_queue.get_nowait() is None


@pytest.mark.asyncio
@pytest.mark.level1
async def test_temporary_completion_does_not_close_stream():
    """A temporary team still emits TEAM_COMPLETED but never closes its own stream."""
    agent = _make_leader()
    snapshot = TeamCompletionSnapshot(member_count=1, task_count=1)
    messager = _wire_completion_handler(agent, snapshot)
    agent._stream_controller.stream_queue = asyncio.Queue()

    event = InnerEventMessage(event_type=InnerEventType.POLL_TASK, payload={})
    await agent._coordination.dispatcher.team_completion.on_poll_task(event)

    messager.publish.assert_awaited_once()
    assert agent._stream_controller.stream_queue.empty()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_persistent_completion_concludes_once_per_rising_edge():
    """The completion marker is enqueued once until the team leaves completion."""
    agent = _make_leader(lifecycle="persistent")
    snapshot = TeamCompletionSnapshot(member_count=1, task_count=1)
    _wire_completion_handler(agent, snapshot)
    agent._stream_controller.stream_queue = asyncio.Queue()

    event = InnerEventMessage(event_type=InnerEventType.POLL_TASK, payload={})
    await agent._coordination.dispatcher.team_completion.on_poll_task(event)
    await agent._coordination.dispatcher.team_completion.on_poll_task(event)

    # marker + sentinel from the first tick only.
    assert agent._stream_controller.stream_queue.qsize() == 2


@pytest.mark.asyncio
@pytest.mark.level1
async def test_rearm_allows_completion_to_conclude_again():
    """rearm() resets the guard so a resumed completed team concludes again."""
    agent = _make_leader(lifecycle="persistent")
    snapshot = TeamCompletionSnapshot(member_count=1, task_count=1)
    _wire_completion_handler(agent, snapshot)
    handler = agent._coordination.dispatcher.team_completion
    agent._stream_controller.stream_queue = asyncio.Queue()

    event = InnerEventMessage(event_type=InnerEventType.POLL_TASK, payload={})
    await handler.on_poll_task(event)
    handler.rearm()
    await handler.on_poll_task(event)

    # Two rising edges → two markers + two sentinels.
    assert agent._stream_controller.stream_queue.qsize() == 4


@pytest.mark.level0
def test_team_spec_enable_taskless_completion_defaults_true():
    """The toggle defaults to True (fixed behavior); False rolls back to
    'empty board never auto-completes' for emergency use."""
    spec = TeamSpec(team_name="t", display_name="t")
    assert spec.enable_taskless_completion is True


@pytest.mark.asyncio
@pytest.mark.level1
async def test_team_completion_skips_publish_when_taskless_disabled():
    """enable_taskless_completion=False + empty board: skip the TEAM_COMPLETED
    publish (emergency rollback at the publish boundary). is_team_completed
    is still consulted and returns its snapshot — the toggle never gates the
    snapshot itself, only the publish boundary downstream of it.
    """
    agent = _make_leader()
    handler = agent._coordination.dispatcher.team_completion
    handler._blueprint.team_spec.enable_taskless_completion = False
    snapshot = TeamCompletionSnapshot(member_count=1, task_count=0)
    messager = _wire_completion_handler(agent, snapshot)

    event = InnerEventMessage(event_type=InnerEventType.POLL_TASK, payload={})
    await handler.on_poll_task(event)

    # Snapshot path ran; publish + finalize are suppressed by the gate.
    handler._infra.team_backend.is_team_completed.assert_awaited_once()
    messager.publish.assert_not_awaited()
    agent.finalize_non_contributing_worktrees.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_team_completion_publishes_taskless_when_enabled():
    """enable_taskless_completion=True (default) + empty board: publish
    TEAM_COMPLETED — the fixed behavior the toggle gates. Guards against the
    gate over-blocking when the toggle is left at its default.
    """
    agent = _make_leader()
    snapshot = TeamCompletionSnapshot(member_count=1, task_count=0)
    messager = _wire_completion_handler(agent, snapshot)

    event = InnerEventMessage(event_type=InnerEventType.POLL_TASK, payload={})
    await agent._coordination.dispatcher.team_completion.on_poll_task(event)

    messager.publish.assert_awaited_once()
    published = messager.publish.await_args.kwargs["message"]
    assert published.event_type == TeamEvent.TEAM_COMPLETED
    assert published.payload["task_count"] == 0
