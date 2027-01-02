# coding: utf-8
"""Tests for EventBus lifecycle."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from openjiuwen.agent_teams.agent.coordination.event_bus import (
    CoordinationEvent,
    EventBus,
    InnerEventMessage,
    InnerEventType,
)
from openjiuwen.agent_teams.agent.coordination.kernel import CoordinationKernel
from openjiuwen.agent_teams.agent.scheduling.scheduler import TeamScheduler
from openjiuwen.agent_teams.harness.state import HarnessState
from openjiuwen.agent_teams.messager.base import MessagerTransportConfig
from openjiuwen.agent_teams.messager.inprocess import InProcessMessager
from openjiuwen.agent_teams.runtime.metadata import (
    merge_pending_resume,
    read_pending_resume,
)
from openjiuwen.agent_teams.schema.events import (
    EventMessage,
    MemberRestartedEvent,
    MemberStatusChangedEvent,
    TeamEvent,
    TeamTopic,
)
from openjiuwen.agent_teams.schema.status import (
    EXECUTION_TRANSITIONS,
    ExecutionStatus,
    MemberStatus,
    is_valid_transition,
)
from openjiuwen.agent_teams.schema.team import TeamRole


class _StubSession:
    """Minimal session exposing the state API the kernel's persistence uses."""

    def __init__(self) -> None:
        self.state: dict = {}

    def update_state(self, data: dict) -> None:
        self.state.update(data)

    def get_state(self, key=None):
        if key is None:
            return self.state
        return self.state.get(key)


def _make_kernel_host(
    memory_manager: object | None = None,
    messager: object | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        member_name="leader-1",
        role=TeamRole.LEADER,
        team_name="test-team",
        resources=SimpleNamespace(
            memory_manager=memory_manager,
            harness=SimpleNamespace(
                stop=AsyncMock(),
                dispose=AsyncMock(),
                # Not PAUSED, so kernel.start's warm-resume hook stays inert.
                state=HarnessState.IDLE,
            ),
        ),
        infra=SimpleNamespace(
            messager=messager,
            team_backend=None,
        ),
        spawn_manager=SimpleNamespace(
            spawned_handles={},
            arm_approval_recovery=MagicMock(),
            disarm_approval_recovery=MagicMock(),
            cancel_approval_recovery_tasks=AsyncMock(),
            cancel_recovery_tasks=AsyncMock(),
            shutdown_all_handles=AsyncMock(),
        ),
        session_manager=SimpleNamespace(
            team_session=None,
            release_session=MagicMock(),
        ),
        stream_controller=SimpleNamespace(
            stream_queue=object(),
            drain_agent_task=AsyncMock(),
            pause_agent=AsyncMock(),
            resume_agent=AsyncMock(),
            close_stream=MagicMock(),
            stop=AsyncMock(),
            emit_team_recovered=MagicMock(),
        ),
        persist_allocator_state=MagicMock(),
    )


@pytest.mark.asyncio
@pytest.mark.level0
@pytest.mark.parametrize("operation", ["pause", "stop"])
async def test_kernel_drains_host_notifications_before_session_release(operation):
    host = _make_kernel_host()
    kernel = CoordinationKernel(host)
    kernel._lifecycle_state = "running"
    kernel._event_bus = SimpleNamespace(stop=AsyncMock(), is_running=True)
    entered, release = asyncio.Event(), asyncio.Event()

    async def drain():
        kernel._event_bus.stop.assert_awaited_once()
        entered.set()
        await release.wait()
        host.session_manager.release_session.assert_not_called()

    kernel._dispatcher = SimpleNamespace(
        group_message=SimpleNamespace(cancel_host_notifications=drain),
        team_completion=SimpleNamespace(wait_for_completion_publish=AsyncMock()),
    )
    task = asyncio.create_task(getattr(kernel, operation)())
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        host.session_manager.release_session.assert_not_called()
    finally:
        release.set()
        await task
    host.session_manager.release_session.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_start_stop_sets_running_flag():
    """start() sets is_running, stop() clears it."""
    loop = EventBus(role=TeamRole.LEADER)
    assert loop.is_running is False

    await loop.start()
    assert loop.is_running is True

    await loop.stop()
    assert loop.is_running is False


@pytest.mark.asyncio
@pytest.mark.level0
async def test_stop_is_idempotent():
    """Calling stop() twice does not raise."""
    loop = EventBus(role=TeamRole.LEADER)
    await loop.start()
    await loop.stop()
    await loop.stop()
    assert loop.is_running is False


@pytest.mark.asyncio
@pytest.mark.level1
async def test_wake_callback_invoked_on_event():
    """When an event is enqueued, the wake callback fires."""
    woke: list[CoordinationEvent] = []

    async def on_wake(event: CoordinationEvent) -> None:
        woke.append(event)

    loop = EventBus(role=TeamRole.LEADER)
    await loop.start(wake_callback=on_wake)

    event = EventMessage(
        event_type=TeamEvent.MESSAGE,
        payload={"msg": "hello"},
    )
    await loop.enqueue(event)
    await asyncio.sleep(0.05)
    await loop.stop()

    assert len(woke) == 1
    assert woke[0].event_type == TeamEvent.MESSAGE


@pytest.mark.asyncio
@pytest.mark.level1
async def test_poll_timer_fires_periodically():
    """Poll timer enqueues synthetic poll events."""
    woke: list[CoordinationEvent] = []

    async def on_wake(event: CoordinationEvent) -> None:
        woke.append(event)

    loop = EventBus(
        role=TeamRole.LEADER,
        mailbox_poll_interval=0.05,
        task_poll_interval=0.05,
    )
    await loop.start(wake_callback=on_wake)

    await asyncio.sleep(0.15)
    await loop.stop()

    mailbox_polls = [
        e for e in woke if isinstance(e, InnerEventMessage) and e.event_type == InnerEventType.POLL_MAILBOX
    ]
    task_polls = [e for e in woke if isinstance(e, InnerEventMessage) and e.event_type == InnerEventType.POLL_TASK]
    assert len(mailbox_polls) >= 2
    assert len(task_polls) >= 2


@pytest.mark.asyncio
@pytest.mark.level0
async def test_pause_extracts_memory_once_and_stop_after_pause_does_not_repeat():
    """Pause owns persistent-team extraction; a later stop does not repeat it."""
    memory_manager = SimpleNamespace(
        extract_after_round=AsyncMock(),
        close=AsyncMock(),
    )
    host = _make_kernel_host(memory_manager)
    kernel = CoordinationKernel(host)
    kernel._lifecycle_state = "running"

    await kernel.pause()
    memory_manager.extract_after_round.assert_awaited_once()

    await kernel.stop()
    memory_manager.extract_after_round.assert_awaited_once()
    memory_manager.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_pause_stops_at_boundary_and_never_hard_cancels():
    """kernel.pause pauses the round; it must never hard-cancel it.

    Regression guard for the root cause: pause used to route through
    ``drain_agent_task`` → ``abort(immediate=True)``, throwing away everything
    the member had done in the round it interrupted mid-way.
    """
    host = _make_kernel_host()
    kernel = CoordinationKernel(host)
    kernel._lifecycle_state = "running"

    await kernel.pause()

    host.stream_controller.pause_agent.assert_awaited_once()
    host.stream_controller.drain_agent_task.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_stop_hard_cancels_the_round():
    """kernel.stop tears the round down: it is discarded outright."""
    host = _make_kernel_host()
    kernel = CoordinationKernel(host)
    kernel._lifecycle_state = "running"

    await kernel.stop()

    host.stream_controller.drain_agent_task.assert_awaited_once()
    host.stream_controller.pause_agent.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_pause_settles_stopped_teammate_execution_before_restart() -> None:
    """A paused teammate reaches IDLE after its runtime stops, then can restart."""
    member = SimpleNamespace(
        member_name="poet-3",
        status=MemberStatus.BUSY.value,
        execution_status=ExecutionStatus.RUNNING.value,
    )
    events: list[str] = []

    async def update_status(member_name: str, team_name: str, status: str) -> bool:
        assert (member_name, team_name) == ("poet-3", "test-team")
        member.status = status
        return True

    async def reset_execution(team_name: str, member_names: tuple[str, ...]) -> int:
        assert (team_name, member_names) == ("test-team", ("poet-3",))
        events.append("reset")
        member.execution_status = ExecutionStatus.IDLE.value
        return 1

    async def shutdown_handles() -> None:
        events.append("shutdown")
        host.spawn_manager.spawned_handles.clear()

    dao = SimpleNamespace(
        update_member_status=update_status,
        reset_paused_member_execution_status=reset_execution,
    )
    host = _make_kernel_host()
    host.infra.team_backend = SimpleNamespace(
        list_member_roster=AsyncMock(return_value=[member]),
        db=SimpleNamespace(member=dao),
    )
    host.spawn_manager.spawned_handles = {"poet-3": object()}
    host.spawn_manager.shutdown_all_handles = AsyncMock(side_effect=shutdown_handles)
    kernel = CoordinationKernel(host)
    kernel._lifecycle_state = "running"

    await kernel.pause()

    assert member.status == MemberStatus.PAUSED.value
    assert member.execution_status == ExecutionStatus.IDLE.value
    assert events == ["shutdown", "reset"]
    assert is_valid_transition(
        ExecutionStatus(member.execution_status),
        ExecutionStatus.STARTING,
        EXECUTION_TRANSITIONS,
    )


@pytest.mark.asyncio
@pytest.mark.level0
async def test_pause_persists_pending_resume_for_a_later_cold_start():
    """A paused leader records what a cold start needs to continue its round."""
    session = _StubSession()
    host = _make_kernel_host()
    host.session_manager.team_session = session
    host.resources.harness.state = HarnessState.PAUSED
    host.resources.harness.paused_query = "the original task"
    kernel = CoordinationKernel(host)
    kernel._lifecycle_state = "running"

    await kernel.pause()

    assert read_pending_resume(session, "test-team") == {"query": "the original task"}


@pytest.mark.asyncio
@pytest.mark.level0
async def test_pause_records_nothing_when_no_round_was_suspended():
    """An idle harness had nothing to suspend, so no marker is written."""
    session = _StubSession()
    host = _make_kernel_host()
    host.session_manager.team_session = session
    host.resources.harness.state = HarnessState.IDLE
    kernel = CoordinationKernel(host)
    kernel._lifecycle_state = "running"

    await kernel.pause()

    assert read_pending_resume(session, "test-team") is None


@pytest.mark.asyncio
@pytest.mark.level0
@pytest.mark.parametrize(
    "resume_fields, expected_replay_query",
    [
        ({}, False),
        ({"replay_query": False}, False),
        ({"replay_query": True}, True),
    ],
    ids=["legacy-marker", "no-replay", "replay-required"],
)
async def test_resume_paused_round_cold_path_consumes_the_marker(
    resume_fields: dict[str, bool], expected_replay_query: bool,
) -> None:
    """A rebuilt (IDLE) harness continues the round the marker recorded.

    This is what makes ``pause -> stop -> start`` behave like ``pause -> resume``.
    """
    session = _StubSession()
    host = _make_kernel_host()
    host.session_manager.team_session = session
    host.resources.harness.state = HarnessState.IDLE
    pending: dict[str, str | bool] = {"query": "the original task"}
    pending.update(resume_fields)
    merge_pending_resume(session, "test-team", pending)
    kernel = CoordinationKernel(host)

    await kernel.resume_paused_round()

    host.stream_controller.resume_agent.assert_awaited_once_with(
        query="the original task", replay_query=expected_replay_query,
    )
    assert read_pending_resume(session, "test-team") is None


@pytest.mark.asyncio
@pytest.mark.level0
@pytest.mark.parametrize("role", [TeamRole.TEAMMATE, TeamRole.EXTERNAL_CLI])
async def test_resume_paused_round_cold_path_is_leader_only(role: TeamRole):
    """A non-leader must not replay the leader's marker from the shared team bucket.

    Every member of a team reads the same session bucket; an external CLI
    harness without pause/resume support crashed on the leader's marker.
    """
    session = _StubSession()
    host = _make_kernel_host()
    host.role = role
    host.session_manager.team_session = session
    host.resources.harness.state = HarnessState.IDLE
    merge_pending_resume(session, "test-team", {"query": "the leader's task"})
    kernel = CoordinationKernel(host)

    await kernel.resume_paused_round()

    host.stream_controller.resume_agent.assert_not_awaited()
    # Left intact for the leader, which is the only consumer.
    assert read_pending_resume(session, "test-team") == {"query": "the leader's task"}


@pytest.mark.asyncio
@pytest.mark.level0
async def test_resume_paused_round_warm_path_ignores_the_marker():
    """A still-PAUSED harness resumes from memory, then drops the marker."""
    session = _StubSession()
    host = _make_kernel_host()
    host.session_manager.team_session = session
    host.resources.harness.state = HarnessState.PAUSED
    merge_pending_resume(session, "test-team", {"query": "unused"})
    kernel = CoordinationKernel(host)

    await kernel.resume_paused_round()

    host.stream_controller.resume_agent.assert_awaited_once_with()
    assert read_pending_resume(session, "test-team") is None


@pytest.mark.asyncio
@pytest.mark.level0
async def test_resume_paused_round_is_noop_without_a_marker():
    """Nothing was paused: the idle harness is left alone."""
    session = _StubSession()
    host = _make_kernel_host()
    host.session_manager.team_session = session
    host.resources.harness.state = HarnessState.IDLE
    kernel = CoordinationKernel(host)

    await kernel.resume_paused_round()

    host.stream_controller.resume_agent.assert_not_awaited()


def _arm_kernel_for_start(host: SimpleNamespace) -> CoordinationKernel:
    """Wire the minimum a ``start`` call needs, short of a real setup().

    ``start`` returns early without an event bus, so the bus and dispatcher
    are stubbed as already-running: this test targets the tail of ``start``,
    not bus construction.
    """
    host.session_manager.bind_session = AsyncMock()
    host.resources.harness.start = AsyncMock()
    host.stream_controller.start = AsyncMock()
    host.seed_member_registry = AsyncMock()
    host.update_status = AsyncMock()
    host.refresh_idle_baseline = MagicMock()
    host.infra.workspace_manager = None
    host.infra.workspace_initialized = True
    # ``start`` reads two spec fields: ``workspace`` (remote URL) and
    # ``evolution_enabled`` (A/C-class write gate). This test targets the
    # resume / leave-alone tail of ``start``, not workspace seeding — keeping
    # evolution off leaves the write block inert, so no files land on disk.
    host.blueprint = SimpleNamespace(spec=SimpleNamespace(workspace=None, evolution_enabled=False))

    kernel = CoordinationKernel(host)
    kernel._event_bus = SimpleNamespace(is_running=True, start=AsyncMock(), enqueue=AsyncMock())
    kernel._dispatcher = SimpleNamespace(team_completion=SimpleNamespace(rearm=MagicMock()))
    return kernel


@pytest.mark.asyncio
@pytest.mark.level0
async def test_start_resumes_a_round_left_paused():
    """``start`` must continue the round a lifecycle pause suspended.

    Regression guard. The resume call used to live in ``notify_team_built``,
    which returns early when there is no scheduler — so an **autonomous** team
    (no scheduler, ever) resumed into silence and silently dropped the work it
    was suspended mid-way through, despite four docs and the method's own
    docstring promising ``start`` resumes it. The other ``resume_paused_round``
    tests call the method directly and so could never catch that; this one
    drives ``start`` itself.
    """
    session = _StubSession()
    host = _make_kernel_host()
    host.session_manager.team_session = session
    host.resources.harness.state = HarnessState.PAUSED
    kernel = _arm_kernel_for_start(host)

    await kernel.start(session)

    kernel._event_bus.enqueue.assert_awaited_once()
    event = kernel._event_bus.enqueue.await_args.args[0]
    assert isinstance(event, InnerEventMessage)
    assert event.event_type == InnerEventType.REFRESH_TEAM_CONTEXT
    host.stream_controller.resume_agent.assert_awaited_once_with()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_start_leaves_an_unpaused_round_alone():
    """A member with nothing suspended is not driven by ``start``."""
    session = _StubSession()
    host = _make_kernel_host()
    host.session_manager.team_session = session
    host.resources.harness.state = HarnessState.IDLE
    kernel = _arm_kernel_for_start(host)

    await kernel.start(session)

    host.stream_controller.resume_agent.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.level0
@pytest.mark.parametrize("cancel_at", ["scheduler_scan", "round_resume"])
async def test_cancel_start_of_paused_scheduled_team(cancel_at):
    host = _make_kernel_host()
    session = _StubSession()
    host.session_manager.team_session = session
    host.resources.harness.state = HarnessState.PAUSED
    host.resources.harness.paused_query = "continue the round"
    host.infra.team_backend = _framework_backend(existing_team=object())
    host.infra.team_backend.db.member = SimpleNamespace(reset_paused_member_execution_status=AsyncMock())
    host.recover_team = AsyncMock()
    kernel = _arm_kernel_for_start(host)
    kernel._lifecycle_state = "paused"
    bus = EventBus(role=TeamRole.LEADER)
    kernel._event_bus = bus
    kernel._dispatcher.dispatch = AsyncMock()
    kernel._dispatcher.team_completion.wait_for_completion_publish = AsyncMock()
    kernel._dispatcher.group_message = SimpleNamespace(cancel_host_notifications=AsyncMock())

    entered = asyncio.Event()

    async def wait_for_cancellation():
        entered.set()
        await asyncio.Future()

    scheduler = TeamScheduler(
        host,
        blueprint=SimpleNamespace(spec=SimpleNamespace(
            team_name=host.team_name, default_max_review_rounds=3, review_stall_timeout=60,
        )),
        infra=host.infra,
    )
    scheduler._scan = AsyncMock(side_effect=wait_for_cancellation if cancel_at == "scheduler_scan" else None)
    kernel._scheduler = scheduler
    host.stream_controller.resume_agent.side_effect = wait_for_cancellation
    start = asyncio.create_task(kernel.start(session))
    try:
        await asyncio.wait_for(entered.wait(), timeout=3)
        assert scheduler.is_active
        assert bus.is_running
        start.cancel()
        with pytest.raises(asyncio.CancelledError):
            await start

        if cancel_at == "round_resume":
            assert kernel._lifecycle_state == "running"
            assert bus.is_running
            await kernel.pause()  # Persistent-team cleanup invoked by Runner finalization.
            host.stream_controller.pause_agent.assert_awaited_once()
            host.stream_controller.close_stream.assert_called_once()
            host.session_manager.release_session.assert_called_once()
        else:
            host.stream_controller.resume_agent.assert_not_awaited()
        assert kernel._lifecycle_state == "paused"
        assert not scheduler.is_active
        assert not bus.is_running
    finally:
        if not start.done():
            start.cancel()
            await asyncio.gather(start, return_exceptions=True)
        await bus.stop()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_stop_extracts_memory_when_stopping_from_running():
    """Direct stop from running performs final memory extraction before teardown."""
    memory_manager = SimpleNamespace(
        extract_after_round=AsyncMock(),
        close=AsyncMock(),
    )
    host = _make_kernel_host(memory_manager)
    kernel = CoordinationKernel(host)
    kernel._lifecycle_state = "running"

    await kernel.stop()

    memory_manager.extract_after_round.assert_awaited_once()
    memory_manager.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_stop_closes_messager_transport():
    """Direct stop closes the current host's messager transport."""
    messager = SimpleNamespace(stop=AsyncMock())
    host = _make_kernel_host(messager=messager)
    kernel = CoordinationKernel(host)
    kernel._lifecycle_state = "running"

    await kernel.stop()

    messager.stop.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_finalize_round_does_not_extract_memory():
    """Round cleanup no longer performs team memory extraction."""
    memory_manager = SimpleNamespace(extract_after_round=AsyncMock())
    host = _make_kernel_host(memory_manager)
    kernel = CoordinationKernel(host)

    await kernel.finalize_round()

    memory_manager.extract_after_round.assert_not_awaited()
    host.stream_controller.stop.assert_awaited_once()
    host.resources.harness.stop.assert_awaited_once()
    assert host.stream_controller.stream_queue is None


# ---------------------------------------------------------------------------
# Framework bootstrap: start() materializes the team (F_122)
# ---------------------------------------------------------------------------


def _framework_spec(**overrides) -> SimpleNamespace:
    """Spec stand-in for a framework-bootstrapped team, as ``start`` reads it."""
    fields = {
        "workspace": None,
        "evolution_enabled": False,
        "bootstrap_mode": "framework",
        "team_display_name": None,
        "team_desc": None,
        "leader": SimpleNamespace(display_name="Team Leader", desc="Plans and verifies"),
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


def _framework_backend(existing_team: object | None) -> SimpleNamespace:
    """Backend stand-in exposing what ``start`` touches: db init, team lookup, build_team."""
    return SimpleNamespace(
        team_name="test-team",
        db=SimpleNamespace(
            initialize=AsyncMock(),
            team=SimpleNamespace(get_team=AsyncMock(return_value=existing_team)),
        ),
        build_team=AsyncMock(),
        get_meeting=AsyncMock(),
        flush_pending_build_events=AsyncMock(),
    )


@pytest.mark.asyncio
@pytest.mark.level0
async def test_start_builds_the_team_when_no_row_exists_under_framework_bootstrap():
    """No team row + ``bootstrap_mode="framework"`` → ``start`` builds the team itself.

    The generic identity comes from the spec (i18n defaults when unset, the
    leader's own display name / desc), with no capability overrides.
    """
    session = _StubSession()
    host = _make_kernel_host()
    host.session_manager.team_session = session
    host.recover_team = AsyncMock()
    kernel = _arm_kernel_for_start(host)
    host.blueprint = SimpleNamespace(spec=_framework_spec())
    backend = _framework_backend(existing_team=None)
    host.infra.team_backend = backend

    await kernel.start(session)

    backend.build_team.assert_awaited_once()
    kwargs = backend.build_team.await_args.kwargs
    assert kwargs["display_name"] == "通用协作团队"
    assert "通用" in kwargs["desc"]
    assert kwargs["leader_display_name"] == "Team Leader"
    assert kwargs["leader_desc"] == "Plans and verifies"
    assert "overrides" not in kwargs
    host.recover_team.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_start_uses_the_configured_team_identity_under_framework_bootstrap():
    """Explicit ``team_display_name`` / ``team_desc`` win over the generic defaults."""
    session = _StubSession()
    host = _make_kernel_host()
    host.session_manager.team_session = session
    host.recover_team = AsyncMock()
    kernel = _arm_kernel_for_start(host)
    host.blueprint = SimpleNamespace(spec=_framework_spec(team_display_name="Ops Crew", team_desc="Runs ops"))
    backend = _framework_backend(existing_team=None)
    host.infra.team_backend = backend

    await kernel.start(session)

    kwargs = backend.build_team.await_args.kwargs
    assert kwargs["display_name"] == "Ops Crew"
    assert kwargs["desc"] == "Runs ops"


@pytest.mark.asyncio
@pytest.mark.level0
async def test_start_rejoins_an_existing_team_under_framework_bootstrap():
    """A team row that is already there is recovered, never rebuilt."""
    session = _StubSession()
    host = _make_kernel_host()
    host.session_manager.team_session = session
    host.recover_team = AsyncMock()
    kernel = _arm_kernel_for_start(host)
    host.blueprint = SimpleNamespace(spec=_framework_spec())
    backend = _framework_backend(existing_team=object())
    host.infra.team_backend = backend

    await kernel.start(session)

    backend.build_team.assert_not_awaited()
    host.recover_team.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_start_leaves_team_building_to_the_leader_by_default():
    """``bootstrap_mode="leader"`` (the default) keeps ``start`` out of team building."""
    session = _StubSession()
    host = _make_kernel_host()
    host.session_manager.team_session = session
    host.recover_team = AsyncMock()
    kernel = _arm_kernel_for_start(host)
    host.blueprint = SimpleNamespace(spec=_framework_spec(bootstrap_mode="leader"))
    backend = _framework_backend(existing_team=None)
    host.infra.team_backend = backend

    await kernel.start(session)

    backend.build_team.assert_not_awaited()
    host.recover_team.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_start_never_builds_a_team_for_a_non_leader():
    """Only the leader kernel materializes the team; a teammate's never does."""
    session = _StubSession()
    host = _make_kernel_host()
    host.role = TeamRole.TEAMMATE
    host.session_manager.team_session = session
    host.recover_team = AsyncMock()
    kernel = _arm_kernel_for_start(host)
    host.blueprint = SimpleNamespace(spec=_framework_spec())
    backend = _framework_backend(existing_team=None)
    host.infra.team_backend = backend

    await kernel.start(session)

    backend.build_team.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_start_flushes_pending_build_events_after_subscription():
    """Framework bootstrap publishes the buffered build events once subscribed.

    ``build_team`` runs before the kernel has subscribed to its topics, so
    it buffers the build-time events on the backend instead of publishing
    them (the bus drops subscriber-less publishes). ``start`` must flush the
    parked buffer, and only after ``subscribe_transport`` succeeded.
    """
    session = _StubSession()
    calls: list[str] = []
    messager = SimpleNamespace(
        subscribe=AsyncMock(side_effect=lambda *args: calls.append("subscribe")),
        register_direct_message_handler=AsyncMock(),
    )
    host = _make_kernel_host(messager=messager)
    host.session_manager.team_session = session
    host.recover_team = AsyncMock()
    kernel = _arm_kernel_for_start(host)
    kernel._event_bus.is_running = False
    kernel._dispatcher.dispatch = AsyncMock()
    host.seed_member_registry.side_effect = lambda: calls.append("seed")
    host.update_status.side_effect = lambda _status: calls.append("ready")
    host.blueprint = SimpleNamespace(spec=_framework_spec())
    backend = _framework_backend(existing_team=None)
    backend.get_meeting.side_effect = lambda: calls.append("meeting")
    backend.flush_pending_build_events = AsyncMock(side_effect=lambda: calls.append("flush"))
    host.infra.team_backend = backend

    await kernel.start(session)

    assert backend.build_team.await_args.kwargs["defer_event_publish"] is True
    backend.flush_pending_build_events.assert_awaited_once()
    topics = [topic for topic in TeamTopic if topic != TeamTopic.MEETING_QUEUE]
    assert calls == ["seed", *(["subscribe"] * len(topics)), "meeting", "ready", "flush"]


@pytest.mark.asyncio
async def test_recovery_buffers_ready_published_during_member_snapshot():
    from openjiuwen.agent_teams.context import get_session_id

    leader = InProcessMessager(config=MessagerTransportConfig(node_id="leader-1"))
    teammate = InProcessMessager(config=MessagerTransportConfig(node_id="recovering-teammate"))
    host = _make_kernel_host(messager=leader)
    host.state = SimpleNamespace(event_listeners=[])
    host.infra.team_backend = _framework_backend(existing_team=object())
    host.recover_team = AsyncMock()
    kernel = _arm_kernel_for_start(host)
    kernel._event_bus.is_running = False
    kernel._dispatcher.dispatch = AsyncMock()
    event = EventMessage.from_event(MemberStatusChangedEvent(
        team_name=host.team_name,
        member_name="recovering-teammate",
        old_status=MemberStatus.RESTARTING.value,
        new_status=MemberStatus.READY.value,
    ))

    async def seed_member_registry():
        host.recover_team.assert_awaited_once()
        kernel._event_bus.start.assert_not_awaited()
        topic = TeamTopic.TEAM.build(get_session_id(), host.team_name)
        await teammate.publish(topic, event)
        await leader.publish(topic, EventMessage.from_event(MemberRestartedEvent(
            team_name=host.team_name, member_name="recovering-teammate",
        )))
        kernel._event_bus.enqueue.assert_awaited_once()

    host.seed_member_registry = seed_member_registry
    try:
        await kernel.start(_StubSession())
        kernel._event_bus.start.assert_awaited_once()
        received = kernel._event_bus.enqueue.await_args_list[0].args[0]
        assert received.event_type == TeamEvent.MEMBER_STATUS_CHANGED
        assert received.get_payload().new_status == MemberStatus.READY.value
    finally:
        await kernel.unsubscribe_transport()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_stage", ["task_subscription", "leader_ready", "build_flush"])
@pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError])
async def test_recovery_discards_failed_start_events_and_retries_same_kernel(monkeypatch, failure_stage, error):
    from openjiuwen.agent_teams.context import get_session_id

    leader = InProcessMessager(config=MessagerTransportConfig(node_id="leader-1"))
    teammate = InProcessMessager(config=MessagerTransportConfig(node_id="retry-teammate"))
    host = _make_kernel_host(messager=leader)
    host.state = SimpleNamespace(event_listeners=[])
    backend = _framework_backend(existing_team=object())
    host.infra.team_backend = backend
    host.recover_team = AsyncMock()
    kernel = _arm_kernel_for_start(host)
    bus = EventBus(role=TeamRole.LEADER)
    kernel._event_bus = bus
    dispatch = AsyncMock()
    kernel._dispatcher.dispatch = dispatch
    session = _StubSession()
    topic = TeamTopic.TEAM.build(get_session_id(), host.team_name)
    task_topic = TeamTopic.TASK.build(get_session_id(), host.team_name)
    original_subscribe = leader.subscribe
    attempts: list[str] = []
    stale_handlers = []
    failing = True

    def ready_event(member_name: str) -> EventMessage:
        return EventMessage.from_event(MemberStatusChangedEvent(
            team_name=host.team_name,
            member_name=member_name,
            old_status=MemberStatus.RESTARTING.value,
            new_status=MemberStatus.READY.value,
        ))

    async def fail_if(stage: str) -> None:
        if failing and failure_stage == stage:
            await teammate.publish(topic, ready_event("stale-member"))
            raise error("startup interrupted")

    async def subscribe(topic_id, handler):
        attempts.append(topic_id)
        await original_subscribe(topic_id, handler)
        if failing and topic_id == topic:
            stale_handlers.append(handler)
        if topic_id == task_topic:
            await fail_if("task_subscription")

    monkeypatch.setattr(leader, "subscribe", subscribe)

    async def update_status(_status):
        await fail_if("leader_ready")

    async def flush():
        await fail_if("build_flush")

    host.update_status.side_effect = update_status
    backend.flush_pending_build_events.side_effect = flush
    try:
        with pytest.raises(error, match="startup interrupted"):
            await kernel.start(session)
        assert not kernel.is_running
        assert not kernel.subscribed_topics
        dispatch.assert_not_awaited()

        failing = False
        attempts.clear()
        await kernel.start(session)
        expected_topics = [
            value.build(get_session_id(), host.team_name)
            for value in TeamTopic
            if value != TeamTopic.MEETING_QUEUE
        ]
        assert attempts == expected_topics
        assert kernel.subscribed_topics == expected_topics

        await stale_handlers[0](ready_event("stale-member"))
        await teammate.publish(topic, ready_event("fresh-member"))
        await asyncio.wait_for(bus._event_queue.join(), timeout=1)
        member_names = [
            call.args[0].get_payload().member_name
            for call in dispatch.await_args_list
            if call.args[0].event_type == TeamEvent.MEMBER_STATUS_CHANGED
        ]
        assert member_names == ["fresh-member"]
    finally:
        await kernel.unsubscribe_transport()
        await bus.stop()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_start_retries_pending_flush_left_by_a_failed_start():
    """A mid-``start`` failure parks the buffer; the next start flushes it.

    Regression guard. The team row already exists after the failed start,
    so the retry takes the recovery branch — without the parked buffer it
    would never publish the one-shot build-time events again, and plugins
    would miss ``team_created`` exactly like the original bug.
    """
    session = _StubSession()
    messager = SimpleNamespace(
        subscribe=AsyncMock(),
        register_direct_message_handler=AsyncMock(),
    )
    host = _make_kernel_host(messager=messager)
    host.session_manager.team_session = session
    host.recover_team = AsyncMock()
    kernel = _arm_kernel_for_start(host)
    host.blueprint = SimpleNamespace(spec=_framework_spec())
    backend = _framework_backend(existing_team=None)
    host.infra.team_backend = backend

    # First start: the team builds, then the tail of ``start`` fails.
    host.update_status = AsyncMock(side_effect=RuntimeError("status backend down"))
    with pytest.raises(RuntimeError, match="status backend down"):
        await kernel.start(session)
    backend.flush_pending_build_events.assert_not_awaited()

    # Retry: the team row is there now, so this start takes the recovery
    # branch — and must still flush what the failed start left parked.
    backend.db.team.get_team.return_value = object()
    host.update_status = AsyncMock()
    await kernel.start(session)

    backend.build_team.assert_awaited_once()
    host.recover_team.assert_awaited_once()
    backend.flush_pending_build_events.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_start_subscription_failure_leaves_pending_buffer_for_retry():
    """A subscription failure surfaces the error; the parked buffer is retried later.

    The flush runs strictly after the subscriptions succeed, so a transport
    failure must never emit the team-created notice on the failing start —
    the next start re-flushes the parked buffer instead.
    """
    session = _StubSession()
    messager = SimpleNamespace(
        subscribe=AsyncMock(side_effect=RuntimeError("transport down")),
        register_direct_message_handler=AsyncMock(),
    )
    host = _make_kernel_host(messager=messager)
    host.session_manager.team_session = session
    host.recover_team = AsyncMock()
    kernel = _arm_kernel_for_start(host)
    host.blueprint = SimpleNamespace(spec=_framework_spec())
    backend = _framework_backend(existing_team=None)
    host.infra.team_backend = backend

    with pytest.raises(RuntimeError, match="transport down"):
        await kernel.start(session)

    backend.flush_pending_build_events.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.level0
@pytest.mark.parametrize("operation", ["pause", "stop"])
@pytest.mark.parametrize("role", [TeamRole.LEADER, TeamRole.TEAMMATE])
async def test_jiuwen_pending_write_does_not_delay_session_release(operation, role):
    from openjiuwen.harness.rails import JiuwenTeamMemoryRail
    from tests.unit_tests.harness.rails.test_jiuwen_memory_rail import MockAgent, MockMemoryProvider

    started, release = asyncio.Event(), asyncio.Event()

    async def write(*_args, **_kwargs):
        started.set()
        await release.wait()

    provider = MockMemoryProvider()
    provider.sync_turn = AsyncMock(side_effect=write)
    provider.shutdown = AsyncMock()
    rail = JiuwenTeamMemoryRail(provider)
    rail.init(MockAgent())
    rail._submit_sources([{"id": "turn", "role": "user", "text": "remember"}])
    host = _make_kernel_host()
    host.role = role
    host.resources.harness.find_rails = MagicMock(return_value=[rail])
    host.resources.harness.dispose.side_effect = rail.close_in_background
    kernel = CoordinationKernel(host)
    kernel._lifecycle_state = "running"
    try:
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.wait_for(getattr(kernel, operation)(), 2)
        host.session_manager.release_session.assert_called_once()
        provider.shutdown.assert_not_awaited()
        assert rail._writes
    finally:
        release.set()
        await asyncio.wait_for(rail.aclose(), 2)
    provider.sync_turn.assert_awaited_once()
    provider.shutdown.assert_awaited_once()
