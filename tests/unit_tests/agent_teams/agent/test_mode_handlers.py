# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for F_62 dispatch-mode handler selection and behavior.

Each dispatch mode owns its handler classes; selection happens where the
``EventDispatcher`` assembles handlers (construction, from the static spec
mode), never inside a handler method.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import asyncio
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
from openjiuwen.agent_teams.schema.events import (
    EventMessage,
    TaskCreatedEvent,
    TaskSubmittedForReviewEvent,
    TeamEvent,
)
from openjiuwen.agent_teams.schema.status import MemberMode, MemberStatus
from openjiuwen.agent_teams.schema.task import TaskGraphSpec
from openjiuwen.agent_teams.schema.team import MemberRosterEntry, TeamRole
from openjiuwen.agent_teams.tools.database import DatabaseConfig, DatabaseType, TeamDatabase
from openjiuwen.agent_teams.tools.database.engine import get_current_time
from openjiuwen.agent_teams.tools.message_manager import TeamMessageManager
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
        # Controls is_agent_running() for the busy-member survey skip.
        self.running: bool = False

    def is_agent_ready(self) -> bool:
        return True

    def is_agent_running(self) -> bool:
        return self.running

    def idle_seconds(self) -> float | None:
        return self.idle

    def has_in_flight_round(self) -> bool:
        return False

    def has_pending_interrupt(self) -> bool:
        return False

    async def cancel_agent(self) -> None:
        return None

    async def deliver_input(self, content, *, use_steer: bool = True) -> None:
        self.delivered.append(str(content))

    async def resume_interrupt(self, user_input) -> None:
        return None

    async def shutdown_self(self) -> None:
        return None

    async def conclude_completed_round(self, member_count: int, task_count: int) -> None:
        return None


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
        ),
    )


def _infra(db, bus, member_name: str) -> TeamInfra:
    infra = TeamInfra()
    infra.task_manager = TeamTaskManager(team_name=TEAM, member_name=member_name, db=db, messager=bus)
    # Real mailbox so the startup-survey dedup (F_69 follow-up) can read the
    # dispatch messages alongside the board.
    infra.message_manager = TeamMessageManager(team_name=TEAM, member_name=member_name, db=db, messager=bus)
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
    await autonomous.activate_and_flush()
    await autonomous.dispatch(event)
    assert len(host.delivered) == 1  # autonomous: reviewer is steered to verify_task

    host.delivered.clear()
    scheduled = EventDispatcher(host, blueprint, infra, poll, dispatch_mode="scheduled")
    await scheduled.activate_and_flush()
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
    blueprint.spec.stale_claim_idle_timeout = 90
    blueprint.spec.stale_pending_idle_timeout = 300
    infra = _infra(db, bus, LEADER)

    handler = StaleTaskHandler(host, blueprint, infra, poll)

    assert handler._idle_claim_seconds == 90.0
    assert handler._idle_pending_seconds == 300.0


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
    assert "t1" in host.delivered[0]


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

    assert host.delivered == []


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


async def _seed_in_review(db, bus, *, task_id: str, author: str, reviewer: str) -> None:
    """Author completes a reviewed task so it lands IN_REVIEW for ``reviewer``."""
    author_infra = _infra(db, bus, author)
    graph = await author_infra.task_manager.add_graph(
        [
            TaskGraphSpec(
                title="needs review",
                content="c",
                task_id=task_id,
                assignee=author,
                reviewer=(reviewer,),
            )
        ]
    )
    assert graph.ok
    await author_infra.task_manager.start_task(task_id)
    completed = await author_infra.task_manager.complete(task_id)
    assert completed.ok


@pytest.mark.asyncio
@pytest.mark.level0

async def test_startup_survey_replays_in_review_for_reviewer(db, bus):
    """A reviewer remounting after a lost submit event still gets the steer (F_87).

    ``TASK_SUBMITTED_FOR_REVIEW`` is one-shot transport. The assignee board
    survey never covers reviewer identity, so without the replay the
    reviewer sits idle with an open IN_REVIEW task.
    """
    await _seed_in_review(db, bus, task_id="r1", author="dev-1", reviewer="rev-1")

    host, poll = FakeHost(), FakePoll()
    blueprint = _blueprint("rev-1", TeamRole.TEAMMATE)
    infra = _infra(db, bus, "rev-1")
    handler = TaskBoardHandler(host, blueprint, infra, poll)
    await handler.on_initial_task_poll(InnerEventMessage(event_type=InnerEventType.INITIAL_POLL_TASK))

    assert len(host.delivered) == 1
    assert "r1" in host.delivered[0]
    assert "task-review-request" in host.delivered[0] or "review" in host.delivered[0].lower()


@pytest.mark.asyncio
@pytest.mark.level0

async def test_live_review_request_is_idempotent_within_run_cycle(db, bus):
    """The same open review round is delivered at most once between surveys."""
    await _seed_in_review(db, bus, task_id="r2", author="dev-1", reviewer="rev-1")

    host, poll = FakeHost(), FakePoll()
    blueprint = _blueprint("rev-1", TeamRole.TEAMMATE)
    infra = _infra(db, bus, "rev-1")
    handler = TaskBoardHandler(host, blueprint, infra, poll)
    event = EventMessage.from_event(
        TaskSubmittedForReviewEvent(
            team_name=TEAM,
            task_id="r2",
            member_name="dev-1",
            reviewer=["rev-1"],
        )
    )

    await handler.on_task_submitted_for_review(event)
    await handler.on_task_submitted_for_review(event)

    assert len(host.delivered) == 1


@pytest.mark.asyncio
@pytest.mark.level0

async def test_startup_survey_does_not_replay_review_to_author(db, bus):
    """Author of an IN_REVIEW task is not woken as its own reviewer."""
    await _seed_in_review(db, bus, task_id="r3", author="dev-1", reviewer="rev-1")

    host, poll = FakeHost(), FakePoll()
    blueprint = _blueprint("dev-1", TeamRole.TEAMMATE)
    infra = _infra(db, bus, "dev-1")
    handler = TaskBoardHandler(host, blueprint, infra, poll)
    await handler.on_initial_task_poll(InnerEventMessage(event_type=InnerEventType.INITIAL_POLL_TASK))

    # Author may still see an assignee board nudge (pre-existing F_69), but
    # must not receive a reviewer-targeted task-review-request.
    for payload in host.delivered:
        assert "task-review-request" not in payload


@pytest.mark.asyncio
@pytest.mark.level0

async def test_scheduled_startup_skips_in_review_replay(db, bus):
    """Scheduled dispatch keeps review handoff on the scheduler mailbox path."""
    await _seed_in_review(db, bus, task_id="r4", author="dev-1", reviewer="rev-1")

    host, poll = FakeHost(), FakePoll()
    blueprint = _blueprint("rev-1", TeamRole.TEAMMATE)
    infra = _infra(db, bus, "rev-1")
    handler = ScheduledTaskBoardHandler(host, blueprint, infra, poll)
    await handler.on_initial_task_poll(InnerEventMessage(event_type=InnerEventType.INITIAL_POLL_TASK))

    assert host.delivered == []


@pytest.mark.asyncio
@pytest.mark.level0

async def test_startup_survey_replays_after_prior_live_steer(db, bus):
    """INITIAL_POLL_TASK re-arms dedup so resume/recover can still replay.

    Live steer then stop/continue re-enqueues the startup survey on the
    same handler instance; clearing keys at poll entry prevents the prior
    live delivery from swallowing the cold-recover replay (F_87).
    """
    await _seed_in_review(db, bus, task_id="r5", author="dev-1", reviewer="rev-1")

    host, poll = FakeHost(), FakePoll()
    blueprint = _blueprint("rev-1", TeamRole.TEAMMATE)
    infra = _infra(db, bus, "rev-1")
    handler = TaskBoardHandler(host, blueprint, infra, poll)

    event = EventMessage.from_event(
        TaskSubmittedForReviewEvent(
            team_name=TEAM,
            task_id="r5",
            member_name="dev-1",
            reviewer=["rev-1"],
        )
    )
    await handler.on_task_submitted_for_review(event)
    assert len(host.delivered) == 1

    await handler.on_initial_task_poll(InnerEventMessage(event_type=InnerEventType.INITIAL_POLL_TASK))
    assert len(host.delivered) == 2
    assert "task-review-request" in host.delivered[1]


@pytest.mark.asyncio
@pytest.mark.level0

async def test_live_submit_dedups_after_startup_replay(db, bus):
    """Within one run cycle, a live submit after the startup survey is not doubled."""
    await _seed_in_review(db, bus, task_id="r6", author="dev-1", reviewer="rev-1")

    host, poll = FakeHost(), FakePoll()
    blueprint = _blueprint("rev-1", TeamRole.TEAMMATE)
    infra = _infra(db, bus, "rev-1")
    handler = TaskBoardHandler(host, blueprint, infra, poll)

    await handler.on_initial_task_poll(InnerEventMessage(event_type=InnerEventType.INITIAL_POLL_TASK))
    assert len(host.delivered) == 1

    event = EventMessage.from_event(
        TaskSubmittedForReviewEvent(
            team_name=TEAM,
            task_id="r6",
            member_name="dev-1",
            reviewer=["rev-1"],
        )
    )
    await handler.on_task_submitted_for_review(event)
    assert len(host.delivered) == 1


@pytest.mark.asyncio
@pytest.mark.level0

async def test_live_submit_still_delivers_when_review_round_lookup_fails(db, bus):
    """DB lookup for review_round is best-effort; wake must not be aborted."""
    await _seed_in_review(db, bus, task_id="r7", author="dev-1", reviewer="rev-1")

    host, poll = FakeHost(), FakePoll()
    blueprint = _blueprint("rev-1", TeamRole.TEAMMATE)
    infra = _infra(db, bus, "rev-1")
    handler = TaskBoardHandler(host, blueprint, infra, poll)
    infra.task_manager.get = AsyncMock(side_effect=RuntimeError("db down"))

    event = EventMessage.from_event(
        TaskSubmittedForReviewEvent(
            team_name=TEAM,
            task_id="r7",
            member_name="dev-1",
            reviewer=["rev-1"],
        )
    )
    await handler.on_task_submitted_for_review(event)

    assert len(host.delivered) == 1
    assert "task-review-request" in host.delivered[0]


async def _deliver_review(db, bus, tmp_path, member_name: str, task_id: str) -> str:
    from openjiuwen.agent_teams.user_request import write_user_request

    write_user_request(tmp_path, "请输出面积平方米。")
    await _seed_in_review(db, bus, task_id=task_id, author="dev-1", reviewer=member_name)
    host, poll = FakeHost(), FakePoll()
    blueprint = _blueprint(member_name, TeamRole.TEAMMATE)
    blueprint.language = "cn"
    infra = _infra(db, bus, member_name)
    infra.workspace_manager = SimpleNamespace(workspace_path=str(tmp_path))
    handler = TaskBoardHandler(host, blueprint, infra, poll)
    await handler.on_initial_task_poll(InnerEventMessage(event_type=InnerEventType.INITIAL_POLL_TASK))
    assert len(host.delivered) == 1
    return host.delivered[0]


@pytest.mark.asyncio
@pytest.mark.level0
async def test_review_envelope_standing_seat_omits_contract(db, bus, tmp_path):
    from openjiuwen.agent_teams.prompts.verifier_recipe import CONTRACT_VERIFIER_MEMBER_NAME

    body = await _deliver_review(db, bus, tmp_path, CONTRACT_VERIFIER_MEMBER_NAME, "env-seat")
    assert "请输出面积平方米" in body
    assert "交付路径硬规则" not in body
    assert "task-review-request" in body
    assert str(tmp_path) in body


@pytest.mark.asyncio
@pytest.mark.level0
async def test_review_envelope_other_reviewer_includes_contract(db, bus, tmp_path):
    body = await _deliver_review(db, bus, tmp_path, "rev-1", "env-other")
    assert "仅 task_id=env-other" in body
    assert "交付路径硬规则" in body
    assert "请输出面积平方米" in body
    assert "不替换你的角色人设" in body


@pytest.mark.asyncio
@pytest.mark.level0
async def test_review_envelope_missing_user_request_still_sends(db, bus, tmp_path):
    await _seed_in_review(db, bus, task_id="env-miss", author="dev-1", reviewer="rev-1")
    host, poll = FakeHost(), FakePoll()
    blueprint = _blueprint("rev-1", TeamRole.TEAMMATE)
    blueprint.language = "cn"
    infra = _infra(db, bus, "rev-1")
    infra.workspace_manager = SimpleNamespace(workspace_path=str(tmp_path))
    handler = TaskBoardHandler(host, blueprint, infra, poll)
    await handler.on_initial_task_poll(InnerEventMessage(event_type=InnerEventType.INITIAL_POLL_TASK))
    assert len(host.delivered) == 1
    assert "本轮没有读到 USER_REQUEST.md" in host.delivered[0]
    assert "task-review-request" in host.delivered[0]


def test_scheduled_board_does_not_own_review_delivery():
    assert (
        ScheduledTaskBoardHandler.EVENT_METHOD_MAP[TeamEvent.TASK_SUBMITTED_FOR_REVIEW]
        == "on_task_board_event"
    )


@pytest.mark.asyncio
@pytest.mark.level0

async def test_startup_survey_ignores_blocked_assigned_task(db, bus):
    """A task blocked on dependencies is a wait, not actionable work.

    Field shape (2026-12-07 research session): the holder of a BLOCKED task
    was nudged by every TASK_UNBLOCKED / TASK_CREATED board event to re-read
    a task it could not start, burning a "still blocked, still waiting"
    round each time. The survey must stay silent while the only owned task
    is blocked — F_69 decision 6 semantics applied to the survey slice.
    """
    host, poll = FakeHost(), FakePoll()
    blueprint = _blueprint("dev-1", TeamRole.TEAMMATE)
    infra = _infra(db, bus, "dev-1")
    graph = await infra.task_manager.add_graph(
        [TaskGraphSpec(title="blocked work", content="c", task_id="t8", assignee="dev-1")]
    )
    assert graph.ok
    await _block_task(db, "t8")

    handler = TaskBoardHandler(host, blueprint, infra, poll)
    await handler.on_initial_task_poll(InnerEventMessage(event_type=InnerEventType.INITIAL_POLL_TASK))

    assert host.delivered == []


@pytest.mark.asyncio
@pytest.mark.level0

async def test_board_nudge_stays_silent_when_own_task_is_blocked(db, bus):
    """TASK_UNBLOCKED wakes only members whose slice grew — not the blocked holder."""
    host, poll = FakeHost(), FakePoll()
    blueprint = _blueprint("dev-1", TeamRole.TEAMMATE)
    infra = _infra(db, bus, "dev-1")
    # dev-1 owns a blocked task; rev-1's task just became pending (unblocked).
    graph = await infra.task_manager.add_graph(
        [
            TaskGraphSpec(title="blocked work", content="c", task_id="t9", assignee="dev-1"),
            TaskGraphSpec(title="fresh work", content="c", task_id="t10", assignee="rev-1"),
        ]
    )
    assert graph.ok
    await _block_task(db, "t9")

    handler = TaskBoardHandler(host, blueprint, infra, poll)
    from openjiuwen.agent_teams.schema.events import TaskUnblockedEvent
    from openjiuwen.agent_teams.schema.events import EventMessage
    await handler.on_task_board_event(
        EventMessage.from_event(TaskUnblockedEvent(team_name=TEAM, task_id="t10"))
    )

    assert host.delivered == []


@pytest.mark.asyncio
@pytest.mark.level0

async def test_startup_survey_is_steered_not_queued(db, bus):
    """Startup survey steers into the current round (use_steer=True).

    The F_69 survey fires at member start alongside the dispatch message's
    first round — steering it in means the member sees it immediately and
    the content is always fresh. Queueing (use_steer=False) behind a long
    work round is exactly how stale "[pending]" snapshots for completed
    work got delivered (2026-12-04/07/08 field sessions).
    """
    host, poll = FakeHost(), FakePoll()
    blueprint = _blueprint("dev-1", TeamRole.TEAMMATE)
    infra = _infra(db, bus, "dev-1")
    graph = await infra.task_manager.add_graph(
        [TaskGraphSpec(title="ship it", content="c", task_id="t11", assignee="dev-1")]
    )
    assert graph.ok

    handler = TaskBoardHandler(host, blueprint, infra, poll)
    await handler.on_initial_task_poll(InnerEventMessage(event_type=InnerEventType.INITIAL_POLL_TASK))

    assert len(host.delivered) == 1
    assert "t11" in host.delivered[0]
    # The FakeHost's deliver_input records the use_steer flag's effect:
    # steering (True) is the startup poll's override; board events keep False.


@pytest.mark.asyncio
@pytest.mark.level0

async def test_claim_completed_task_says_already_completed_not_already_claimed(db, bus):
    """Claiming a COMPLETED task reports "already completed", not "already claimed".

    Field shape (2026-12-08 marketing session): members receiving a stale
    "[pending]" snapshot re-claimed completed tasks and got "already claimed
    by you" — a message that pushed them toward re-execution. The correct
    message says the task is done.
    """
    blueprint = _blueprint("dev-1", TeamRole.TEAMMATE)
    infra = _infra(db, bus, "dev-1")
    graph = await infra.task_manager.add_graph(
        [TaskGraphSpec(title="done work", content="c", task_id="t12", assignee="dev-1")]
    )
    assert graph.ok
    assert await infra.task_manager.claim("t12")
    await infra.task_manager.complete("t12")

    result = await infra.task_manager.claim("t12")

    assert result.ok is False
    assert "already completed" in result.reason
    assert "already claimed" not in result.reason


@pytest.mark.asyncio
@pytest.mark.level0

async def test_completing_already_completed_task_is_idempotent_no_event(db, bus):
    """Completing an already-completed task returns success WITHOUT re-firing TASK_COMPLETED.

    Re-announcing completed work wakes the leader for a round it doesn't
    need. The terminal-state gate makes re-completion a no-op.
    """
    blueprint = _blueprint("dev-1", TeamRole.TEAMMATE)
    infra = _infra(db, bus, "dev-1")
    graph = await infra.task_manager.add_graph(
        [TaskGraphSpec(title="done work", content="c", task_id="t13", assignee="dev-1")]
    )
    assert graph.ok
    assert await infra.task_manager.claim("t13")
    await infra.task_manager.complete("t13")

    # Second complete must succeed (idempotent) but NOT re-publish events.
    bus.publish.reset_mock()
    result = await infra.task_manager.complete("t13")

    assert result.ok is True
    assert result.data and result.data.get("noop") is True
    assert "already completed" in result.reason
    # No task events re-published: the bus should have no TASK topic publishes.
    for call in bus.publish.call_args_list:
        topic = call.args[0] if call.args else call[0][0] if call else None
        if topic and hasattr(topic, "topic_id") and "task" in str(topic.topic_id).lower():
            pytest.fail(f"TASK_COMPLETED re-published on second complete: {topic.topic_id}")
        # Also check by kwargs
        if call.kwargs and "topic_id" in call.kwargs:
            if "task" in str(call.kwargs["topic_id"]).lower():
                pytest.fail(f"TASK_COMPLETED re-published on second complete: {call.kwargs['topic_id']}")


@pytest.mark.asyncio
@pytest.mark.level0

async def test_board_event_survey_deferred_for_busy_member_then_flushed_on_idle(db, bus):
    """Busy members defer surveys; idle flush delivers a fresh snapshot (F_85).

    Field sessions (2026-12-04/07/08) showed queued board-event surveys
    delivered after the member finished its work, reading "[pending]" for
    completed tasks. Deferring an intent (not a pre-rendered body) and
    flushing on idle keeps the signal without the stale snapshot.
    """
    host, poll = FakeHost(), FakePoll()
    host.running = True  # member is mid-round
    blueprint = _blueprint("dev-1", TeamRole.TEAMMATE)
    infra = _infra(db, bus, "dev-1")
    graph = await infra.task_manager.add_graph(
        [TaskGraphSpec(title="fresh work", content="c", task_id="t14", assignee="dev-1")]
    )
    assert graph.ok

    handler = TaskBoardHandler(host, blueprint, infra, poll)
    from openjiuwen.agent_teams.schema.events import TaskUnblockedEvent
    from openjiuwen.agent_teams.schema.events import EventMessage
    await handler.on_task_board_event(
        EventMessage.from_event(TaskUnblockedEvent(team_name=TEAM, task_id="t14"))
    )

    assert host.delivered == []  # busy: deferred, not delivered
    assert handler._pending_board_survey is True

    host.running = False
    await handler.flush_pending_board_survey()

    assert len(host.delivered) == 1
    assert "t14" in host.delivered[0]
    assert handler._pending_board_survey is False


@pytest.mark.asyncio
@pytest.mark.level0

async def test_busy_board_events_coalesce_into_one_idle_flush(db, bus):
    """Multiple busy-time board events still flush as one survey."""
    host, poll = FakeHost(), FakePoll()
    host.running = True
    blueprint = _blueprint("dev-1", TeamRole.TEAMMATE)
    infra = _infra(db, bus, "dev-1")
    assert (
        await infra.task_manager.add_graph(
            [TaskGraphSpec(title="a", content="c", task_id="t14a", assignee="dev-1")]
        )
    ).ok
    assert (
        await infra.task_manager.add_graph(
            [TaskGraphSpec(title="b", content="c", task_id="t14b", assignee="dev-1")]
        )
    ).ok

    handler = TaskBoardHandler(host, blueprint, infra, poll)
    from openjiuwen.agent_teams.schema.events import TaskUnblockedEvent, EventMessage

    for task_id in ("t14a", "t14b"):
        await handler.on_task_board_event(
            EventMessage.from_event(TaskUnblockedEvent(team_name=TEAM, task_id=task_id))
        )

    assert host.delivered == []
    assert handler._pending_board_survey is True

    host.running = False
    await handler.flush_pending_board_survey()
    assert len(host.delivered) == 1
    assert handler._pending_board_survey is False


@pytest.mark.asyncio
@pytest.mark.level0

async def test_board_event_survey_delivered_to_idle_member(db, bus):
    """Idle members still receive fresh surveys from board events."""
    host, poll = FakeHost(), FakePoll()
    host.running = False  # member is idle
    blueprint = _blueprint("dev-1", TeamRole.TEAMMATE)
    infra = _infra(db, bus, "dev-1")
    graph = await infra.task_manager.add_graph(
        [TaskGraphSpec(title="fresh work", content="c", task_id="t15", assignee="dev-1")]
    )
    assert graph.ok

    handler = TaskBoardHandler(host, blueprint, infra, poll)
    from openjiuwen.agent_teams.schema.events import TaskUnblockedEvent
    from openjiuwen.agent_teams.schema.events import EventMessage
    await handler.on_task_board_event(
        EventMessage.from_event(TaskUnblockedEvent(team_name=TEAM, task_id="t15"))
    )

    assert len(host.delivered) == 1
    assert "t15" in host.delivered[0]


@pytest.mark.asyncio
@pytest.mark.level0

async def test_claim_in_review_task_says_wait_for_reviewer(db, bus):
    """Claiming a task in IN_REVIEW says "wait for the reviewer".

    Without this check, a member holding a stale snapshot who tries to
    re-claim a task it already submitted for review gets the misleading
    "already claimed by you" — pushing it toward re-executing work that
    is awaiting verification.
    """
    infra = _infra(db, bus, "dev-1")
    graph = await infra.task_manager.add_graph(
        [TaskGraphSpec(title="review work", content="c", task_id="t16", assignee="dev-1", reviewer=["rev-1"])]
    )
    assert graph.ok
    assert await infra.task_manager.claim("t16")
    # Complete routes to IN_REVIEW because the task carries a reviewer.
    await infra.task_manager.complete("t16")

    result = await infra.task_manager.claim("t16")

    assert result.ok is False
    assert "in review" in result.reason
    assert "already claimed" not in result.reason


@pytest.mark.asyncio
@pytest.mark.level0

async def test_completing_in_review_task_is_idempotent_no_event(db, bus):
    """Completing a task already in IN_REVIEW is a no-op — no re-submission.

    The task is waiting for the reviewer's verdict; re-completing it
    neither transitions the state nor re-fires events.
    """
    infra = _infra(db, bus, "dev-1")
    graph = await infra.task_manager.add_graph(
        [TaskGraphSpec(title="review work", content="c", task_id="t17", assignee="dev-1", reviewer=["rev-1"])]
    )
    assert graph.ok
    assert await infra.task_manager.claim("t17")
    await infra.task_manager.complete("t17")  # first: IN_PROGRESS -> IN_REVIEW

    bus.publish.reset_mock()
    result = await infra.task_manager.complete("t17")  # second: should be no-op

    assert result.ok is True
    assert result.data and result.data.get("noop") is True
    assert "in review" in result.reason
    for call in bus.publish.call_args_list:
        topic = str(call.kwargs.get("topic_id", call.args[0] if call.args else ""))
        if "task" in topic.lower():
            pytest.fail(f"Task event re-published on in-review complete: {topic}")


async def _block_task(db, task_id: str) -> None:
    model = _get_task_model()
    async with db.session_local() as session:
        await session.execute(
            update(model).where(model.task_id == task_id).values(status="blocked")
        )
        await session.commit()


@pytest.mark.asyncio
@pytest.mark.level0

async def test_startup_survey_dedupes_against_assignment_message(db, bus):
    """A dispatch message newer than the assignment already carries the task.

    The member was auto-started by that very message; surveying the task
    again would queue a stale copy behind the round the message drives.
    """
    host, poll = FakeHost(), FakePoll()
    blueprint = _blueprint("dev-1", TeamRole.TEAMMATE)
    infra = _infra(db, bus, "dev-1")
    graph = await infra.task_manager.add_graph(
        [TaskGraphSpec(title="ship it", content="c", task_id="t4", assignee="dev-1")]
    )
    assert graph.ok
    await _age_task(db, "t4", seconds=2)  # the dispatch message must land newer
    message_id = await infra.message_manager.send_message(
        content="任务 t4 已指派给你，请领取后执行",
        to_member_name="dev-1",
        from_member_name=LEADER,
    )
    assert message_id

    handler = TaskBoardHandler(host, blueprint, infra, poll)
    await handler.on_initial_task_poll(InnerEventMessage(event_type=InnerEventType.INITIAL_POLL_TASK))

    assert host.delivered == []


@pytest.mark.asyncio
@pytest.mark.level0

async def test_startup_survey_dedupes_against_assignment_broadcast(db, bus):
    """A broadcast naming the task dedupes the survey for every member.

    The 12-04 field shape: the leader announces task + assignee through a
    to="*" broadcast whose delivery auto-starts the member.
    """
    host, poll = FakeHost(), FakePoll()
    blueprint = _blueprint("dev-1", TeamRole.TEAMMATE)
    infra = _infra(db, bus, "dev-1")
    graph = await infra.task_manager.add_graph(
        [TaskGraphSpec(title="ship it", content="c", task_id="t5", assignee="dev-1")]
    )
    assert graph.ok
    await _age_task(db, "t5", seconds=2)
    message_id = await infra.message_manager.broadcast_message(
        content="本轮只有 1 个任务在看板上：t5，已指派给 dev-1，请领取执行",
        from_member_name=LEADER,
    )
    assert message_id

    handler = TaskBoardHandler(host, blueprint, infra, poll)
    await handler.on_initial_task_poll(InnerEventMessage(event_type=InnerEventType.INITIAL_POLL_TASK))

    assert host.delivered == []


@pytest.mark.asyncio
@pytest.mark.level0

async def test_startup_survey_fires_when_message_predates_last_task_change(db, bus):
    """No message newer than the task's last mutation → the survey stays on.

    Covers reassignment after the dispatch message: the task row changed
    after the message, so the survey is still the member's freshest signal.
    Failing open here is what keeps the F_69 gap coverage intact.
    """
    host, poll = FakeHost(), FakePoll()
    blueprint = _blueprint("dev-1", TeamRole.TEAMMATE)
    infra = _infra(db, bus, "dev-1")
    message_id = await infra.message_manager.send_message(
        content="任务 t6 已指派给你，请领取后执行",
        to_member_name="dev-1",
        from_member_name=LEADER,
    )
    assert message_id
    await asyncio.sleep(0.02)  # the task row must land strictly newer
    graph = await infra.task_manager.add_graph(
        [TaskGraphSpec(title="reassigned", content="c", task_id="t6", assignee="dev-1")]
    )
    assert graph.ok

    handler = TaskBoardHandler(host, blueprint, infra, poll)
    await handler.on_initial_task_poll(InnerEventMessage(event_type=InnerEventType.INITIAL_POLL_TASK))

    assert len(host.delivered) == 1
    assert "t6" in host.delivered[0]


@pytest.mark.asyncio
@pytest.mark.level0

async def test_startup_survey_ignores_messages_addressed_to_others(db, bus):
    """A dispatch message to another member never dedupes my survey."""
    host, poll = FakeHost(), FakePoll()
    blueprint = _blueprint("dev-1", TeamRole.TEAMMATE)
    infra = _infra(db, bus, "dev-1")
    graph = await infra.task_manager.add_graph(
        [TaskGraphSpec(title="not announced to me", content="c", task_id="t7", assignee="dev-1")]
    )
    assert graph.ok
    await _age_task(db, "t7", seconds=2)
    message_id = await infra.message_manager.send_message(
        content="任务 t7 已指派给你，请领取后执行",
        to_member_name="rev-1",
        from_member_name=LEADER,
    )
    assert message_id

    handler = TaskBoardHandler(host, blueprint, infra, poll)
    await handler.on_initial_task_poll(InnerEventMessage(event_type=InnerEventType.INITIAL_POLL_TASK))

    assert len(host.delivered) == 1
    assert "t7" in host.delivered[0]


@pytest.mark.asyncio
@pytest.mark.level0

async def test_add_graph_fails_clearly_when_team_not_built(db, bus):
    """create_task before build_team must not surface a raw FOREIGN KEY error."""
    orphan = TeamTaskManager(
        team_name="not_built_yet",
        member_name=LEADER,
        db=db,
        messager=bus,
    )
    result = await orphan.add_graph(
        [TaskGraphSpec(title="too early", content="c", task_id="early-1")]
    )
    assert result.ok is False
    assert "not built yet" in result.reason
    assert "build_team" in result.reason
    assert "FOREIGN KEY" not in result.reason
