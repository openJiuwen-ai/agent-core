# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for F_62 dispatch-mode handler selection and behavior.

Each dispatch mode owns its handler classes; selection happens where the
``EventDispatcher`` assembles handlers (construction, from the static spec
mode), never inside a handler method.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from sqlalchemy import update

from openjiuwen.agent_teams.agent.coordination.dispatcher import EventDispatcher
from openjiuwen.agent_teams.agent.coordination.event_bus import InnerEventMessage, InnerEventType
from openjiuwen.agent_teams.agent.coordination.handlers import (
    ScheduledStaleTaskHandler,
    ScheduledTaskBoardHandler,
    StaleTaskHandler,
    TaskBoardHandler,
)
from openjiuwen.agent_teams.agent.infra import TeamInfra
from openjiuwen.agent_teams.context import reset_session_id, set_session_id
from openjiuwen.agent_teams.messager import Messager
from openjiuwen.harness.task_loop.loop_queues import DeferredInput
from openjiuwen.agent_teams.schema.events import (
    EventMessage,
    TaskCancelledEvent,
    TaskCreatedEvent,
    TaskRevokedEvent,
    TaskSubmittedForReviewEvent,
    TaskUpdatedEvent,
    TeamEvent,
)
from openjiuwen.agent_teams.schema.status import MemberMode, MemberStatus
from openjiuwen.agent_teams.schema.task import TaskGraphSpec
from openjiuwen.agent_teams.schema.team import MemberRosterEntry, TeamRole
from openjiuwen.agent_teams.tools.database import DatabaseConfig, DatabaseType, TeamDatabase
from openjiuwen.agent_teams.tools.database.engine import get_current_time
from openjiuwen.agent_teams.tools.models import _get_task_model
from openjiuwen.agent_teams.tools.task_manager import TeamTaskManager
from openjiuwen.core.single_agent import AgentCard

TEAM = "mode_team"
LEADER = "leader"


@pytest_asyncio.fixture
async def db():
    token = set_session_id("mode_session")
    database = TeamDatabase(DatabaseConfig(db_type=DatabaseType.SQLITE, connection_string=":memory:"))
    try:
        await database.initialize()
        await database.team.create_team(team_name=TEAM, display_name="Mode Team", leader_member_name=LEADER)
        for name in (LEADER, "dev-1", "rev-1"):
            await database.member.create_member(
                member_name=name,
                team_name=TEAM,
                display_name=name,
                agent_card=AgentCard().model_dump_json(),
                status="READY",
                mode=MemberMode.BUILD_MODE.value,
            )
        yield database
    finally:
        reset_session_id(token)
        await database.close()


class FakeHost:
    """Duck-typed DispatcherHost recording round deliveries."""

    def __init__(self):
        self.delivered: list = []
        # Autonomous stall detection reads the member's idle clock (F_65);
        # None models a busy member, a float models seconds spent idle.
        self.idle: float | None = None
        # Member-side exhaustion probe (default: healthy dispatch cycle).
        self.exhausted = False
        # Leader-side takeover timer (default: no armed exhaustion nudge).
        self.takeover_pending = False
        self.promote_result = True
        self.promote_calls = 0

    def is_member_exhausted(self) -> bool:
        return self.exhausted

    def has_pending_takeover_nudge(self) -> bool:
        return self.takeover_pending

    async def promote_member_exhausted_takeover(self) -> bool:
        self.promote_calls += 1
        if self.promote_result:
            self.takeover_pending = False
        return self.promote_result

    def is_agent_ready(self) -> bool:
        return True

    def is_agent_running(self) -> bool:
        return False

    def idle_seconds(self) -> float | None:
        return self.idle

    def has_in_flight_round(self) -> bool:
        return False

    def has_pending_interrupt(self) -> bool:
        return False

    async def cancel_agent(self) -> None:
        return None

    async def deliver_input(self, content, *, use_steer: bool = True) -> None:
        self.delivered.append(content)

    async def resume_interrupt(self, user_input) -> None:
        return None

    async def shutdown_self(self) -> None:
        return None

    async def conclude_completed_round(self, member_count: int, task_count: int) -> None:
        return None


async def render_deliveries(deliveries: list) -> list[str]:
    """Resolve recorded deliveries to their texts.

    Board surveys arrive as ``DeferredInput`` (rendered at follow-up drain
    time in production); render them here. A None render means the survey
    found nothing to say and is dropped, so it burns no round.
    """
    texts: list[str] = []
    for item in deliveries:
        if isinstance(item, DeferredInput):
            text = await item.renderer()
            if text is not None:
                texts.append(text)
        else:
            texts.append(item)
    return texts


class FakePoll:
    def __init__(self):
        self.resumed = 0

    async def pause_polls(self) -> None:
        return None

    async def resume_polls(self) -> None:
        self.resumed += 1


def _blueprint(member_name: str, role: TeamRole):
    return SimpleNamespace(
        member_name=member_name,
        role=role,
        lifecycle="temporary",
        team_spec=SimpleNamespace(dispatch_mode="autonomous"),
        spec=SimpleNamespace(
            reliability=None,
            stale_claim_idle_timeout=600,
            stale_pending_idle_timeout=600,
            stale_inprogress_silence_timeout=600,
            stale_inprogress_age_timeout=1800,
        ),
    )


def _infra(db, bus, member_name: str) -> TeamInfra:
    infra = TeamInfra()
    infra.task_manager = TeamTaskManager(team_name=TEAM, member_name=member_name, db=db, messager=bus)
    # The autonomous stale-pending sweep asks the roster whether anyone is
    # free before prompting the leader, and stall escalation resolves the
    # leader by name — both go through the backend.
    backend = MagicMock()
    backend.list_member_roster = AsyncMock(
        return_value=[
            MemberRosterEntry(member_name="dev-1", display_name="Dev", status=MemberStatus.READY.value),
        ],
    )
    backend.resolve_leader_member_name = AsyncMock(return_value=LEADER)
    # 沉默巡检的单连接探针走 team_backend.db——接真实内存库与团队名
    backend.db = db
    backend.team_name = TEAM
    infra.team_backend = backend
    return infra


@pytest_asyncio.fixture
async def bus():
    yield AsyncMock(spec=Messager)


async def _age_task(db, task_id: str, seconds: int) -> None:
    model = _get_task_model()
    async with db.session_local() as session:
        await session.execute(
            update(model)
            .where(model.task_id == task_id)
            .values(updated_at=get_current_time() - seconds * 1000)
        )
        await session.commit()


# ---------------------------------------------------------------------------
# Dispatcher-level selection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.level0
async def test_dispatcher_selects_handler_classes_by_mode(db, bus):
    host, poll = FakeHost(), FakePoll()
    blueprint = _blueprint(LEADER, TeamRole.LEADER)
    infra = _infra(db, bus, LEADER)

    autonomous = EventDispatcher(host, blueprint, infra, poll)
    assert type(autonomous.task_board) is TaskBoardHandler
    assert type(autonomous.stale_task) is StaleTaskHandler
    assert autonomous.dispatch_mode == "autonomous"

    scheduled = EventDispatcher(host, blueprint, infra, poll, dispatch_mode="scheduled")
    assert type(scheduled.task_board) is ScheduledTaskBoardHandler
    assert type(scheduled.stale_task) is ScheduledStaleTaskHandler
    assert scheduled.dispatch_mode == "scheduled"

    with pytest.raises(KeyError):
        EventDispatcher(host, blueprint, infra, poll, dispatch_mode="bogus")


@pytest.mark.asyncio
@pytest.mark.level1
async def test_dispatch_routes_by_mode_handler_set(db, bus):
    """The same reviewer-targeted submit steers under autonomous, not scheduled."""
    host, poll = FakeHost(), FakePoll()
    blueprint = _blueprint("rev-1", TeamRole.TEAMMATE)
    infra = _infra(db, bus, "rev-1")
    event = EventMessage.from_event(
        TaskSubmittedForReviewEvent(team_name=TEAM, task_id="t1", member_name="dev-1", reviewer=["rev-1"])
    )

    autonomous = EventDispatcher(host, blueprint, infra, poll)
    await autonomous.dispatch(event)
    assert len(host.delivered) == 1  # autonomous: reviewer is steered to verify_task

    host.delivered.clear()
    scheduled = EventDispatcher(host, blueprint, infra, poll, dispatch_mode="scheduled")
    await scheduled.dispatch(event)
    assert host.delivered == []  # scheduled: the scheduler's mail owns the handoff


# ---------------------------------------------------------------------------
# Scheduled handler behavior
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.level0
async def test_scheduled_board_event_keeps_polls_without_nudge(db, bus):
    host, poll = FakeHost(), FakePoll()
    blueprint = _blueprint(LEADER, TeamRole.LEADER)
    infra = _infra(db, bus, LEADER)
    graph = await infra.task_manager.add_graph(
        [TaskGraphSpec(title="w", content="c", task_id="t1", assignee="dev-1")]
    )
    assert graph.ok
    event = EventMessage.from_event(TaskCreatedEvent(team_name=TEAM, task_id="t1", status="pending"))

    autonomous = TaskBoardHandler(host, blueprint, infra, poll)
    await autonomous.on_task_board_event(event)
    assert len(host.delivered) == 1  # the leader surveys the board

    host.delivered.clear()
    scheduled = ScheduledTaskBoardHandler(host, blueprint, infra, poll)
    await scheduled.on_task_board_event(event)
    assert host.delivered == []  # awareness belongs to the scheduler
    assert poll.resumed >= 2  # polling stays alive in both modes


@pytest.mark.asyncio
@pytest.mark.level1
async def test_scheduled_poll_skips_leader_pending_sweep(db, bus):
    host, poll = FakeHost(), FakePoll()
    blueprint = _blueprint(LEADER, TeamRole.LEADER)
    infra = _infra(db, bus, LEADER)
    # Unclaimed work — autonomous dispatch creates tasks without an assignee.
    graph = await infra.task_manager.add_graph([TaskGraphSpec(title="w", content="c", task_id="t1")])
    assert graph.ok
    # The leader has been idle past stale_pending_idle_timeout, and the roster
    # (see _infra) reports a free teammate: exactly the autonomous stall.
    host.idle = 700
    tick = InnerEventMessage(event_type=InnerEventType.POLL_TASK)

    autonomous = StaleTaskHandler(host, blueprint, infra, poll)
    await autonomous.on_poll_task(tick)
    assert len(host.delivered) == 1  # the stale-pending self-prompt fires

    host.delivered.clear()
    scheduled = ScheduledStaleTaskHandler(host, blueprint, infra, poll)
    await scheduled.on_poll_task(tick)
    assert host.delivered == []  # scheduled never runs the pending sweep at all


@pytest.mark.asyncio
@pytest.mark.level1
async def test_stall_thresholds_come_from_the_spec(db, bus):
    """Stall thresholds are per-team tunables read off the spec (F_65)."""
    host, poll = FakeHost(), FakePoll()
    blueprint = _blueprint(LEADER, TeamRole.LEADER)
    blueprint.spec.stale_claim_idle_timeout = 120
    blueprint.spec.stale_pending_idle_timeout = 300
    infra = _infra(db, bus, LEADER)

    handler = StaleTaskHandler(host, blueprint, infra, poll)

    assert handler._idle_claim_seconds == 120.0
    assert handler._idle_pending_seconds == 300.0


@pytest.mark.asyncio
@pytest.mark.level0
async def test_stale_pending_defers_to_armed_takeover_nudge(db, bus):
    """接管提示待触发时，未指派 PENDING 交给它，不再自唤醒。"""
    host, poll = FakeHost(), FakePoll()
    host.idle = 700
    host.takeover_pending = True
    blueprint = _blueprint(LEADER, TeamRole.LEADER)
    infra = _infra(db, bus, LEADER)
    graph = await infra.task_manager.add_graph(
        [TaskGraphSpec(title="repooled", content="c", task_id="t1")]
    )
    assert graph.ok

    handler = StaleTaskHandler(host, blueprint, infra, poll)
    await handler.on_poll_task(InnerEventMessage(event_type=InnerEventType.POLL_TASK))

    assert host.promote_calls == 1
    assert host.delivered == []


@pytest.mark.asyncio
@pytest.mark.level0
async def test_idle_leader_gets_takeover_prompt_before_stale_threshold(db, bus):
    """单成员耗尽：leader 一空闲就提前注入接管提示，不等 120s。"""
    host, poll = FakeHost(), FakePoll()
    host.idle = 5
    host.takeover_pending = True
    blueprint = _blueprint(LEADER, TeamRole.LEADER)
    infra = _infra(db, bus, LEADER)
    graph = await infra.task_manager.add_graph(
        [TaskGraphSpec(title="repooled", content="c", task_id="t1")]
    )
    assert graph.ok

    handler = StaleTaskHandler(host, blueprint, infra, poll)
    await handler.on_poll_task(InnerEventMessage(event_type=InnerEventType.POLL_TASK))

    assert host.promote_calls == 1
    assert host.delivered == []


@pytest.mark.asyncio
@pytest.mark.level1
async def test_idle_leader_without_takeover_still_waits_for_threshold(db, bus):
    """无接管提示时，空闲不足阈值仍不触发任何提示。"""
    host, poll = FakeHost(), FakePoll()
    host.idle = 5
    blueprint = _blueprint(LEADER, TeamRole.LEADER)
    infra = _infra(db, bus, LEADER)
    graph = await infra.task_manager.add_graph(
        [TaskGraphSpec(title="parked", content="c", task_id="t1")]
    )
    assert graph.ok

    handler = StaleTaskHandler(host, blueprint, infra, poll)
    await handler.on_poll_task(InnerEventMessage(event_type=InnerEventType.POLL_TASK))

    assert host.promote_calls == 0
    assert host.delivered == []


@pytest.mark.asyncio
@pytest.mark.level1
async def test_stale_pending_falls_back_when_early_takeover_fails(db, bus):
    """提前注入失败时回退到 stale-pending 自提示，不丢唤醒。"""
    host, poll = FakeHost(), FakePoll()
    host.idle = 700
    host.takeover_pending = True
    host.promote_result = False
    blueprint = _blueprint(LEADER, TeamRole.LEADER)
    infra = _infra(db, bus, LEADER)
    graph = await infra.task_manager.add_graph(
        [TaskGraphSpec(title="repooled", content="c", task_id="t1")]
    )
    assert graph.ok

    handler = StaleTaskHandler(host, blueprint, infra, poll)
    await handler.on_poll_task(InnerEventMessage(event_type=InnerEventType.POLL_TASK))

    assert host.promote_calls == 1
    assert len(host.delivered) == 1


@pytest.mark.asyncio
@pytest.mark.level1
async def test_early_takeover_keeps_never_started_prompt(db, bus):
    """提前接管只收走未指派片，拉起失败的回滚任务仍要提示。"""
    host, poll = FakeHost(), FakePoll()
    host.idle = 700
    host.takeover_pending = True
    blueprint = _blueprint(LEADER, TeamRole.LEADER)
    infra = _infra(db, bus, LEADER)
    graph = await infra.task_manager.add_graph(
        [
            TaskGraphSpec(title="unassigned", content="c", task_id="t1"),
            TaskGraphSpec(title="ghost", content="c", task_id="t2", assignee="rev-1"),
        ]
    )
    assert graph.ok
    infra.team_backend.list_member_roster = AsyncMock(
        return_value=[
            MemberRosterEntry(
                member_name="rev-1",
                display_name="Rev",
                status=MemberStatus.UNSTARTED.value,
            ),
        ],
    )

    handler = StaleTaskHandler(host, blueprint, infra, poll)
    await handler.on_poll_task(InnerEventMessage(event_type=InnerEventType.POLL_TASK))

    assert host.promote_calls == 1
    rendered = await render_deliveries(host.delivered)
    assert len(rendered) == 1
    assert "t2" in rendered[0]
    assert "t1" not in rendered[0]


@pytest.mark.asyncio
@pytest.mark.level1
async def test_scheduled_claim_sweep_still_reads_updated_at(db, bus):
    """Scheduled dispatch keeps the pre-F_65 ``updated_at`` claim sweep.

    Re-basing scheduled onto the runtime idle clock was deliberately out of
    F_65's scope. The sweep must therefore still fire off an aged task row
    even though no idle clock is reported at all (``host.idle is None``) —
    a state that vetoes the autonomous sweep outright.
    """
    host, poll = FakeHost(), FakePoll()
    blueprint = _blueprint("dev-1", TeamRole.TEAMMATE)
    infra = _infra(db, bus, "dev-1")
    graph = await infra.task_manager.add_graph([TaskGraphSpec(title="w", content="c", task_id="t9")])
    assert graph.ok
    claimed = await infra.task_manager.claim("t9")
    assert claimed.ok
    await _age_task(db, "t9", seconds=3600)
    host.idle = None

    scheduled = ScheduledStaleTaskHandler(host, blueprint, infra, poll)
    await scheduled.on_poll_task(InnerEventMessage(event_type=InnerEventType.POLL_TASK))

    assert len(host.delivered) == 1


@pytest.mark.asyncio
@pytest.mark.level1
async def test_review_vote_key_is_scheduled_only(db, bus):
    assert TeamEvent.TASK_REVIEW_VOTE not in TaskBoardHandler.EVENT_METHOD_MAP
    assert ScheduledTaskBoardHandler.EVENT_METHOD_MAP[TeamEvent.TASK_REVIEW_VOTE] == "on_task_board_event"
    for key in (TeamEvent.TASK_SUBMITTED_FOR_REVIEW, TeamEvent.TASK_VERIFIED, TeamEvent.TASK_REVISION_REQUESTED):
        assert ScheduledTaskBoardHandler.EVENT_METHOD_MAP[key] == "on_task_board_event"


@pytest.mark.asyncio
@pytest.mark.level0
async def test_startup_survey_surfaces_work_assigned_while_member_was_down(db, bus):
    """A teammate coming up sees the task assigned to it before it started.

    Assignment at creation time is announced only by a transient
    TASK_CLAIMED event, which a member still UNSTARTED can never receive.
    The startup survey is what closes that gap (F_69).
    """
    host, poll = FakeHost(), FakePoll()
    blueprint = _blueprint("dev-1", TeamRole.TEAMMATE)
    infra = _infra(db, bus, "dev-1")
    graph = await infra.task_manager.add_graph(
        [TaskGraphSpec(title="ship it", content="c", task_id="t1", assignee="dev-1")]
    )
    assert graph.ok

    handler = TaskBoardHandler(host, blueprint, infra, poll)
    await handler.on_initial_task_poll(InnerEventMessage(event_type=InnerEventType.INITIAL_POLL_TASK))

    assert len(host.delivered) == 1
    rendered = await render_deliveries(host.delivered)
    assert len(rendered) == 1
    assert "t1" in rendered[0]


@pytest.mark.asyncio
@pytest.mark.level0
async def test_startup_survey_is_silent_when_nothing_is_for_this_member(db, bus):
    """Starting into a board holding only other members' work burns no round."""
    host, poll = FakeHost(), FakePoll()
    blueprint = _blueprint("dev-1", TeamRole.TEAMMATE)
    infra = _infra(db, bus, "dev-1")
    graph = await infra.task_manager.add_graph(
        [TaskGraphSpec(title="not yours", content="c", task_id="t2", assignee="rev-1")]
    )
    assert graph.ok

    handler = TaskBoardHandler(host, blueprint, infra, poll)
    await handler.on_initial_task_poll(InnerEventMessage(event_type=InnerEventType.INITIAL_POLL_TASK))

    # A deferred survey is queued but renders to None (nothing for this
    # member) — the drain drops it, so no round burns.
    assert await render_deliveries(host.delivered) == []


@pytest.mark.asyncio
@pytest.mark.level0
async def test_scheduled_startup_survey_defers_to_the_scheduler(db, bus):
    """Scheduled dispatch has its own delivery for this — a survey double-sends.

    The scheduler's start scan runs on every wake and its handoff lands in
    the mailbox as a durable row, which the startup mailbox sweep drains.
    """
    host, poll = FakeHost(), FakePoll()
    blueprint = _blueprint("dev-1", TeamRole.TEAMMATE)
    infra = _infra(db, bus, "dev-1")
    graph = await infra.task_manager.add_graph(
        [TaskGraphSpec(title="ship it", content="c", task_id="t3", assignee="dev-1")]
    )
    assert graph.ok
    tick = InnerEventMessage(event_type=InnerEventType.INITIAL_POLL_TASK)

    autonomous = TaskBoardHandler(host, blueprint, infra, poll)
    await autonomous.on_initial_task_poll(tick)
    assert len(host.delivered) == 1

    host.delivered.clear()
    scheduled = ScheduledTaskBoardHandler(host, blueprint, infra, poll)
    await scheduled.on_initial_task_poll(tick)
    assert host.delivered == []


@pytest.mark.asyncio
@pytest.mark.level0
async def test_exhausted_member_is_not_nudged_by_board_events(db, bus):
    """耗尽成员不再被看板 survey 唤醒。
    """
    host, poll = FakeHost(), FakePoll()
    host.exhausted = True
    blueprint = _blueprint("dev-1", TeamRole.TEAMMATE)
    infra = _infra(db, bus, "dev-1")
    graph = await infra.task_manager.add_graph(
        [TaskGraphSpec(title="claimable", content="c", task_id="t1")]
    )
    assert graph.ok
    event = EventMessage.from_event(
        TaskCreatedEvent(team_name=TEAM, task_id="t1", status="pending")
    )

    handler = TaskBoardHandler(host, blueprint, infra, poll)
    await handler.on_task_board_event(event)

    assert host.delivered == []
    assert poll.resumed >= 1  # 轮询保活不受影响


@pytest.mark.asyncio
@pytest.mark.level0
async def test_exhausted_member_ignores_self_targeted_notifications(db, bus):
    """自指的取消/撤回/变更通知不得把耗尽成员重新拉起。
    """
    cases = (
        (TaskCancelledEvent(team_name=TEAM, member_name="dev-1", task_id="t-cancel"), "on_task_cancelled"),
        (TaskRevokedEvent(team_name=TEAM, member_name="dev-1", task_id="t-revoke"), "on_task_revoked"),
        (TaskUpdatedEvent(team_name=TEAM, member_name="dev-1", task_id="t-update"), "on_task_updated"),
    )
    for event, method_name in cases:
        host, poll = FakeHost(), FakePoll()
        host.exhausted = True
        blueprint = _blueprint("dev-1", TeamRole.TEAMMATE)
        infra = _infra(db, bus, "dev-1")
        handler = TaskBoardHandler(host, blueprint, infra, poll)

        await getattr(handler, method_name)(EventMessage.from_event(event))

        assert host.delivered == [], method_name


@pytest.mark.asyncio
@pytest.mark.level0
async def test_healthy_member_still_receives_self_notifications(db, bus):
    """闸只针对耗尽成员：健康成员的自指通知照常投递。"""
    host, poll = FakeHost(), FakePoll()
    blueprint = _blueprint("dev-1", TeamRole.TEAMMATE)
    infra = _infra(db, bus, "dev-1")
    handler = TaskBoardHandler(host, blueprint, infra, poll)

    event = EventMessage.from_event(
        TaskCancelledEvent(team_name=TEAM, member_name="dev-1", task_id="t1")
    )
    await handler.on_task_cancelled(event)

    assert len(host.delivered) == 1
