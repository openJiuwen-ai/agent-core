# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for HITT (Human in the Team) feature.

Covers:
- Reserved name enforcement and auto-injection by ``TeamAgentSpec``.
- ``TeamBackend.build_team(enable_hitt=True)`` registering the
  human_agent member as READY.
- Human agent tool permission filtering.
- Task lock (``UpdateTaskTool``) honoring the human_agent claim.
- Message manager auto-marking messages to/for human_agent as read.
- ``interaction`` module routing (parse_mention, UserInbox,
  HumanAgentInbox).
- ``prompts.sections.build_team_hitt_section`` role-specific content.
- ``prompts.sections.build_team_role_section`` avatar channel contract
  (``human_agent_policy``), which owns controller vs user separation.
"""

from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from openjiuwen.agent_teams.constants import (
    HUMAN_AGENT_MEMBER_NAME,
    RESERVED_MEMBER_NAMES,
    USER_PSEUDO_MEMBER_NAME,
)
from openjiuwen.agent_teams.context import (
    reset_session_id,
    set_session_id,
)
from openjiuwen.agent_teams.interaction import (
    HumanAgentInbox,
    HumanAgentNotEnabledError,
    UserInbox,
    is_reserved_name,
    parse_mention,
)
from openjiuwen.agent_teams.messager import Messager
from openjiuwen.agent_teams.prompts import (
    build_team_hitt_section,
    build_team_role_section,
)
from openjiuwen.agent_teams.schema.blueprint import (
    LeaderSpec,
    TeamAgentSpec,
)
from openjiuwen.agent_teams.schema.deep_agent_spec import DeepAgentSpec
from openjiuwen.agent_teams.schema.status import (
    ExecutionStatus,
    MemberStatus,
    TaskStatus,
)
from openjiuwen.agent_teams.schema.events import TeamEvent
from openjiuwen.agent_teams.schema.team import (
    TeamMemberSpec,
    TeamRole,
)
from openjiuwen.agent_teams.tools.database import (
    DatabaseConfig,
    DatabaseType,
    TeamDatabase,
)
from openjiuwen.agent_teams.tools.team import CapabilityOverrides, TeamBackend
from openjiuwen.agent_teams.tools.team_tools import (
    HUMAN_AGENT_TOOLS,
    create_team_tools,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def db_config() -> DatabaseConfig:
    return DatabaseConfig(db_type=DatabaseType.SQLITE, connection_string=":memory:")


@pytest_asyncio.fixture
async def db(db_config):
    token = set_session_id("hitt_session")
    database = TeamDatabase(db_config)
    try:
        await database.initialize()
        yield database
    finally:
        await database.close()
        reset_session_id(token)


@pytest_asyncio.fixture
async def messager():
    yield AsyncMock(spec=Messager)


@pytest_asyncio.fixture
async def team_backend(db, messager):
    backend = TeamBackend(
        team_name="hitt_team",
        member_name="team_leader",
        is_leader=True,
        db=db,
        messager=messager,
    )
    yield backend


@pytest_asyncio.fixture
async def hitt_team_backend(db, messager):
    """TeamBackend with HITT capability enabled and a default human_agent predefined.

    Mirrors the old "enable_hitt=True auto-injects default human_agent"
    convenience that legacy fixtures relied on, but expressed via the new
    explicit-declaration contract.
    """
    backend = TeamBackend(
        team_name="hitt_team",
        member_name="team_leader",
        is_leader=True,
        db=db,
        messager=messager,
        predefined_members=[
            TeamMemberSpec(
                member_name=HUMAN_AGENT_MEMBER_NAME,
                display_name="Human",
                role_type=TeamRole.HUMAN_AGENT,
                desc="Default human collaborator",
            ),
        ],
        enable_hitt=True,
    )
    yield backend


# ---------------------------------------------------------------------------
# Router / reserved names
# ---------------------------------------------------------------------------


@pytest.mark.level0
def test_parse_mention_returns_target_and_body():
    assert parse_mention("@dev-1 please start task 123") == (
        "dev-1",
        "please start task 123",
    )


@pytest.mark.level0
def test_parse_mention_none_when_no_prefix():
    assert parse_mention("just a regular message") is None


@pytest.mark.level0
def test_parse_mention_none_when_empty():
    assert parse_mention("") is None


@pytest.mark.level0
def test_parse_mention_none_when_only_mention():
    # "@dev-1" without body → no body group, regex miss
    assert parse_mention("@dev-1") is None


@pytest.mark.level0
def test_parse_mention_allows_reserved_target():
    # Reserved names are valid mention targets: user may @leader / @human_agent
    parsed = parse_mention("@human_agent you decide")
    assert parsed == ("human_agent", "you decide")


@pytest.mark.level0
def test_is_reserved_name_enforced():
    for name in ("user", "team_leader", "human_agent"):
        assert is_reserved_name(name) is True
    assert is_reserved_name("backend-dev-1") is False


# ---------------------------------------------------------------------------
# TeamAgentSpec — auto-injection + validation
# ---------------------------------------------------------------------------


def _minimal_spec(**overrides) -> TeamAgentSpec:
    agents = {"leader": DeepAgentSpec()}
    base: dict = {"agents": agents, "team_name": "hitt_team"}
    base.update(overrides)
    return TeamAgentSpec(**base)


@pytest.mark.level0
def test_enable_hitt_with_declared_human_agent_passes_validation():
    """Spec.enable_hitt=True with at least one HUMAN_AGENT predefined is valid."""
    pre = TeamMemberSpec(
        member_name=HUMAN_AGENT_MEMBER_NAME,
        display_name="Custom Human",
        role_type=TeamRole.HUMAN_AGENT,
        desc="Custom persona",
    )
    spec = _minimal_spec(enable_hitt=True, predefined_members=[pre])
    spec._validate_hitt_consistency()  # must not raise


@pytest.mark.level0
def test_enable_hitt_true_without_human_agent_predefined_passes():
    """Spec.enable_hitt=True with no predefined HUMAN_AGENT is allowed (dynamic spawn path)."""
    spec = _minimal_spec(enable_hitt=True)
    spec._validate_hitt_consistency()  # must not raise


@pytest.mark.level0
def test_enable_hitt_false_with_human_agent_predefined_raises():
    """Spec.enable_hitt=False with a HUMAN_AGENT predefined is a misconfiguration."""
    pre = TeamMemberSpec(
        member_name=HUMAN_AGENT_MEMBER_NAME,
        display_name="Custom Human",
        role_type=TeamRole.HUMAN_AGENT,
        desc="Custom persona",
    )
    spec = _minimal_spec(enable_hitt=False, predefined_members=[pre])
    from openjiuwen.core.common.exception.errors import BaseError

    with pytest.raises(BaseError, match="enable_hitt=False"):
        spec._validate_hitt_consistency()


@pytest.mark.level0
def test_enable_hitt_false_no_human_agent_predefined_passes():
    """Spec.enable_hitt=False with no HUMAN_AGENT predefined is the default valid case."""
    spec = _minimal_spec(enable_hitt=False)
    spec._validate_hitt_consistency()  # must not raise


@pytest.mark.level0
def test_leader_member_name_cannot_be_reserved():
    spec = _minimal_spec(leader=LeaderSpec(member_name=HUMAN_AGENT_MEMBER_NAME))
    with pytest.raises(ValueError, match="reserved"):
        spec._validate_reserved_names()


@pytest.mark.level0
def test_predefined_member_cannot_use_reserved_name():
    pre = TeamMemberSpec(
        member_name=USER_PSEUDO_MEMBER_NAME,
        display_name="x",
        desc="x",
    )
    spec = _minimal_spec(predefined_members=[pre])
    with pytest.raises(ValueError, match="reserved name"):
        spec._validate_reserved_names()


# ---------------------------------------------------------------------------
# TeamBackend — human_agent registration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.level0
async def test_build_team_with_predefined_human_agent_registers_member(hitt_team_backend, db):
    """Spec-declared HUMAN_AGENT members are spawned during build_team when HITT is on."""
    await hitt_team_backend.build_team(
        display_name="HITT Team",
        desc="test",
        leader_display_name="Leader",
        leader_desc="Leader persona",
    )
    member = await db.member.get_member(HUMAN_AGENT_MEMBER_NAME, "hitt_team")
    assert member is not None
    # Phase 2: human agent enters the standard UNSTARTED → spawn flow so
    # the leader's startup sweep brings up a real DeepAgent for it.
    assert member.status == MemberStatus.UNSTARTED.value
    assert member.execution_status == ExecutionStatus.IDLE.value
    assert hitt_team_backend.hitt_enabled() is True


@pytest.mark.asyncio
@pytest.mark.level0
async def test_build_team_without_hitt_skips_human_agent(team_backend, db):
    """No HUMAN_AGENT predefined and HITT off → no human members get spawned."""
    await team_backend.build_team(
        display_name="Plain Team",
        desc="test",
        leader_display_name="Leader",
        leader_desc="Leader persona",
    )
    member = await db.member.get_member(HUMAN_AGENT_MEMBER_NAME, "hitt_team")
    assert member is None
    assert team_backend.hitt_enabled() is False


@pytest.mark.asyncio
@pytest.mark.level0
async def test_build_team_arg_enable_hitt_true_with_spec_false_raises(team_backend):
    """build_team(enable_hitt=True) cannot exceed the spec ceiling when spec.enable_hitt=False."""
    from openjiuwen.core.common.exception.errors import BaseError

    with pytest.raises(BaseError, match="capability ceiling"):
        await team_backend.build_team(
            display_name="x",
            desc="y",
            leader_display_name="Leader",
            leader_desc="z",
            overrides=CapabilityOverrides(enable_hitt=True),
        )


@pytest.mark.asyncio
@pytest.mark.level0
async def test_build_team_arg_enable_hitt_false_overrides_spec_true(hitt_team_backend, db):
    """build_team(enable_hitt=False) downgrades the runtime flag, skips predefined humans."""
    await hitt_team_backend.build_team(
        display_name="HITT Team",
        desc="test",
        leader_display_name="Leader",
        leader_desc="Leader persona",
        overrides=CapabilityOverrides(enable_hitt=False),
    )
    member = await db.member.get_member(HUMAN_AGENT_MEMBER_NAME, "hitt_team")
    assert member is None
    assert hitt_team_backend.hitt_enabled() is False


@pytest.mark.asyncio
@pytest.mark.level0
async def test_build_team_arg_enable_hitt_none_inherits_spec(hitt_team_backend):
    """build_team(enable_hitt=None) inherits the spec ceiling — HITT stays engaged."""
    await hitt_team_backend.build_team(
        display_name="HITT Team",
        desc="test",
        leader_display_name="Leader",
        leader_desc="Leader persona",
    )
    assert hitt_team_backend.hitt_enabled() is True


@pytest.mark.asyncio
@pytest.mark.level0
async def test_backend_spawn_human_agent_blocked_when_hitt_disabled(team_backend):
    """Direct backend.spawn_human_agent gate prevents human spawn when HITT is off."""
    result = await team_backend.spawn_human_agent(member_name="alice")
    assert result.ok is False
    assert "HITT capability is disabled" in (result.reason or "")


# ---------------------------------------------------------------------------
# Tool permissions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.level0
async def test_human_agent_role_tool_set(team_backend):
    """human_agent gets view_task + member_complete_task + send_message —
    no claim_task and no leader-only coordination tools.

    ``send_message`` is exposed so the user can ask the avatar to relay
    outbound messages ("tell the leader I'm in a meeting"); the HITT
    prompt section enforces the "user-driven only" constraint, not the
    tool's ``invoke()``.

    workspace_meta is attached by TeamToolRail elsewhere when a
    workspace_manager is configured, so it's not part of this set.
    """
    tools = create_team_tools(role="human_agent", agent_team=team_backend)
    names = sorted(tool.card.name for tool in tools if tool.card is not None)
    assert names == sorted(HUMAN_AGENT_TOOLS)
    assert "send_message" in names
    assert "member_complete_task" in names
    assert "view_task" in names
    assert "claim_task" not in names
    assert "update_task" not in names
    assert "spawn_teammate" not in names


@pytest.mark.asyncio
@pytest.mark.level0
async def test_leader_role_tools_exclude_human_agent_only(team_backend):
    tools = create_team_tools(role="leader", agent_team=team_backend)
    names = {tool.card.name for tool in tools if tool.card is not None}
    # Leader must retain build_team/update_task/create_task/send_message etc.
    assert {"build_team", "update_task", "send_message"}.issubset(names)
    # member_complete_task is a member-side tool, not a leader-side one
    assert "member_complete_task" not in names


# ---------------------------------------------------------------------------
# Human-agent task start semantics
# ---------------------------------------------------------------------------


def _tool_by_name(tools, name: str):
    return next(tool for tool in tools if tool.card.name == name)


def _published_events(backend, event_type: TeamEvent):
    return [
        call.kwargs["message"]
        for call in backend.messager.publish.call_args_list
        if call.kwargs.get("message") is not None and call.kwargs["message"].event_type == event_type
    ]


@pytest.mark.asyncio
@pytest.mark.level0
async def test_create_task_assigned_to_human_starts_immediately(built_team, db):
    """A ready human-assigned task starts without requiring claim_task."""
    from openjiuwen.agent_teams.tools.task_manager import TeamTaskManager

    create_task = _tool_by_name(create_team_tools(role="leader", agent_team=built_team), "create_task")

    result = await create_task.invoke(
        {
            "tasks": [
                {
                    "task_id": "t-human-ready",
                    "title": "Human task",
                    "content": "Do the human-owned work.",
                    "assignee": HUMAN_AGENT_MEMBER_NAME,
                }
            ]
        }
    )

    assert result.success, result.error
    task = await built_team.task_manager.get("t-human-ready")
    assert task.status == TaskStatus.IN_PROGRESS.value
    assert task.assignee == HUMAN_AGENT_MEMBER_NAME
    started = _published_events(built_team, TeamEvent.TASK_STARTED)
    assert len(started) == 1
    assert started[0].payload["task_id"] == "t-human-ready"
    assert started[0].payload["member_name"] == HUMAN_AGENT_MEMBER_NAME

    human_task_manager = TeamTaskManager(
        team_name=built_team.team_name,
        member_name=HUMAN_AGENT_MEMBER_NAME,
        db=db,
        messager=built_team.messager,
    )
    complete = await human_task_manager.complete("t-human-ready")
    assert complete.ok, complete.reason
    assert (await built_team.task_manager.get("t-human-ready")).status == TaskStatus.COMPLETED.value


@pytest.mark.asyncio
@pytest.mark.level0
async def test_unblocked_task_assigned_to_human_starts_immediately(built_team, db):
    """A blocked human-assigned task starts when its dependencies resolve."""
    from openjiuwen.agent_teams.schema.task import TaskGraphSpec
    from openjiuwen.agent_teams.tools.task_manager import TeamTaskManager
    from openjiuwen.core.single_agent.schema.agent_card import AgentCard

    await db.member.create_member(
        member_name="dev-1",
        team_name=built_team.team_name,
        display_name="Dev",
        agent_card=AgentCard(name="Dev").model_dump_json(),
        status=MemberStatus.READY.value,
    )

    graph = await built_team.task_manager.add_graph(
        [
            TaskGraphSpec(task_id="t-upstream", title="Upstream", content="Finish first", assignee="dev-1"),
            TaskGraphSpec(
                task_id="t-human-blocked",
                title="Human after dependency",
                content="Continue after upstream.",
                assignee=HUMAN_AGENT_MEMBER_NAME,
                depends_on=("t-upstream",),
            ),
        ]
    )
    assert graph.ok, graph.reason
    blocked = await built_team.task_manager.get("t-human-blocked")
    assert blocked.status == TaskStatus.BLOCKED.value
    assert blocked.assignee == HUMAN_AGENT_MEMBER_NAME

    start_upstream = await built_team.task_manager.start_task("t-upstream")
    assert start_upstream.ok, start_upstream.reason

    dev_task_manager = TeamTaskManager(
        team_name=built_team.team_name,
        member_name="dev-1",
        db=db,
        messager=built_team.messager,
    )
    complete = await dev_task_manager.complete("t-upstream")
    assert complete.ok, complete.reason

    unblocked = await built_team.task_manager.get("t-human-blocked")
    assert unblocked.status == TaskStatus.IN_PROGRESS.value
    assert unblocked.assignee == HUMAN_AGENT_MEMBER_NAME
    started = _published_events(built_team, TeamEvent.TASK_STARTED)
    assert [event.payload["task_id"] for event in started] == ["t-upstream", "t-human-blocked"]
    unblocked_events = _published_events(built_team, TeamEvent.TASK_UNBLOCKED)
    assert len(unblocked_events) == 1
    assert unblocked_events[0].payload["task_id"] == "t-human-blocked"


@pytest.mark.asyncio
@pytest.mark.level0
async def test_scheduled_dispatch_leaves_human_task_pending_for_scheduler(built_team, db):
    """Under scheduled dispatch the scheduler owns the start and its handoff."""
    from openjiuwen.agent_teams.schema.task import TaskGraphSpec
    from openjiuwen.agent_teams.tools.task_manager import TeamTaskManager

    scheduled_task_manager = TeamTaskManager(
        team_name=built_team.team_name,
        member_name=built_team.member_name,
        db=db,
        messager=built_team.messager,
        dispatch_mode="scheduled",
    )

    graph = await scheduled_task_manager.add_graph(
        [
            TaskGraphSpec(
                task_id="t-human-scheduled",
                title="Human task",
                content="Do the human-owned work.",
                assignee=HUMAN_AGENT_MEMBER_NAME,
            ),
        ]
    )

    assert graph.ok, graph.reason
    task = await scheduled_task_manager.get("t-human-scheduled")
    assert task.status == TaskStatus.PENDING.value
    assert task.assignee == HUMAN_AGENT_MEMBER_NAME
    assert _published_events(built_team, TeamEvent.TASK_STARTED) == []


# ---------------------------------------------------------------------------
# Task lock (UpdateTaskTool) — leader cannot cancel/reassign human_agent tasks
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def built_team(hitt_team_backend, db):
    await hitt_team_backend.build_team(
        display_name="HITT Team",
        desc="t",
        leader_display_name="Leader",
        leader_desc="persona",
    )
    yield hitt_team_backend


async def _create_and_assign(backend, db, task_id: str, assignee: str) -> None:
    create_result = await backend.task_manager.add(
        title="t",
        content="c",
        task_id=task_id,
    )
    assert create_result.ok, create_result.reason
    result = await backend.task_manager.assign(task_id, assignee)
    assert result.ok, result.reason


@pytest.mark.asyncio
@pytest.mark.level0
async def test_cancel_task_owned_by_human_agent_is_refused(built_team, db):
    from openjiuwen.agent_teams.tools.locales import make_translator
    from openjiuwen.agent_teams.tools.team_tools import UpdateTaskTool

    await _create_and_assign(built_team, db, "t-1", HUMAN_AGENT_MEMBER_NAME)
    tool = UpdateTaskTool(built_team, make_translator("cn"))
    out = await tool.invoke({"task_id": "t-1", "status": "cancelled"})
    assert out.success is False
    assert "人类成员" in out.error
    # Task itself must still be claimed by human_agent.
    task = await built_team.task_manager.get("t-1")
    assert task.status == TaskStatus.IN_PROGRESS.value
    assert task.assignee == HUMAN_AGENT_MEMBER_NAME


@pytest.mark.asyncio
@pytest.mark.level0
async def test_reassign_task_owned_by_human_agent_is_refused(built_team, db):
    from openjiuwen.agent_teams.tools.locales import make_translator
    from openjiuwen.agent_teams.tools.team_tools import UpdateTaskTool

    await _create_and_assign(built_team, db, "t-2", HUMAN_AGENT_MEMBER_NAME)
    tool = UpdateTaskTool(built_team, make_translator("cn"))
    out = await tool.invoke({"task_id": "t-2", "assignee": "other-member"})
    assert out.success is False
    assert "人类成员" in out.error
    task = await built_team.task_manager.get("t-2")
    assert task.assignee == HUMAN_AGENT_MEMBER_NAME


@pytest.mark.asyncio
@pytest.mark.level0
async def test_cancel_all_preserves_human_agent_claimed_task(built_team, db):
    # One human-claimed + one unassigned: cancel_all must keep the former.
    await _create_and_assign(built_team, db, "t-human", HUMAN_AGENT_MEMBER_NAME)
    await built_team.task_manager.add(
        title="open",
        content="c",
        task_id="t-open",
    )

    from openjiuwen.agent_teams.tools.locales import make_translator
    from openjiuwen.agent_teams.tools.team_tools import UpdateTaskTool

    tool = UpdateTaskTool(built_team, make_translator("cn"))
    out = await tool.invoke({"task_id": "*", "status": "cancelled"})
    assert out.success is True

    preserved = await built_team.task_manager.get("t-human")
    released = await built_team.task_manager.get("t-open")
    assert preserved.status == TaskStatus.IN_PROGRESS.value
    assert released.status == TaskStatus.CANCELLED.value


# ---------------------------------------------------------------------------
# Task lock lifts once the human member leaves the team
#
# The lock exists to stop the leader stealing work from under a live human.
# A human the leader has shut down is no longer there to do it, so the task it
# still holds must become an ordinary orphan — otherwise shutting down an
# unresponsive human strands that task forever: nobody can finish it and the
# leader may not touch it.
# ---------------------------------------------------------------------------


async def _depart(backend, member_name: str, status: MemberStatus) -> None:
    """Drive ``member_name`` out of the team through the real shutdown path.

    ``shutdown_member`` only accepts a started member, so bring the member to
    READY first (``build_team`` registers humans as UNSTARTED). It leaves the
    member at SHUTDOWN_REQUESTED; pass ``MemberStatus.SHUTDOWN`` to also settle
    the terminal transition the avatar performs when it finally collapses.
    """
    started = await backend.db.member.update_member_status(
        member_name, backend.team_name, MemberStatus.READY.value
    )
    assert started
    result = await backend.shutdown_member(member_name, force=True)
    assert result.ok, result.reason
    if status == MemberStatus.SHUTDOWN:
        settled = await backend.db.member.update_member_status(member_name, backend.team_name, status.value)
        assert settled


@pytest.mark.asyncio
@pytest.mark.level0
@pytest.mark.parametrize("departed_status", [MemberStatus.SHUTDOWN_REQUESTED, MemberStatus.SHUTDOWN])
async def test_cancel_task_owned_by_departed_human_agent_is_allowed(built_team, db, departed_status):
    """Both departed statuses lift the lock, not just the terminal one.

    SHUTDOWN_REQUESTED has to count: an avatar stuck mid-round may never reach
    SHUTDOWN, and waiting for it would restore the very wedge this prevents.
    """
    from openjiuwen.agent_teams.tools.locales import make_translator
    from openjiuwen.agent_teams.tools.team_tools import UpdateTaskTool

    await _create_and_assign(built_team, db, "t-gone", HUMAN_AGENT_MEMBER_NAME)
    await _depart(built_team, HUMAN_AGENT_MEMBER_NAME, departed_status)

    tool = UpdateTaskTool(built_team, make_translator("cn"))
    out = await tool.invoke({"task_id": "t-gone", "status": "cancelled"})
    assert out.success is True, out.error
    assert (await built_team.task_manager.get("t-gone")).status == TaskStatus.CANCELLED.value


@pytest.mark.asyncio
@pytest.mark.level0
async def test_reassign_task_owned_by_departed_human_agent_is_allowed(built_team, db):
    from openjiuwen.core.single_agent.schema.agent_card import AgentCard
    from openjiuwen.agent_teams.tools.locales import make_translator
    from openjiuwen.agent_teams.tools.team_tools import UpdateTaskTool

    await _create_and_assign(built_team, db, "t-gone", HUMAN_AGENT_MEMBER_NAME)
    await _depart(built_team, HUMAN_AGENT_MEMBER_NAME, MemberStatus.SHUTDOWN_REQUESTED)
    await built_team.spawn_member(
        member_name="dev-1",
        display_name="Dev",
        agent_card=AgentCard(name="Dev"),
    )

    tool = UpdateTaskTool(built_team, make_translator("cn"))
    out = await tool.invoke({"task_id": "t-gone", "assignee": "dev-1"})
    assert out.success is True, out.error
    assert (await built_team.task_manager.get("t-gone")).assignee == "dev-1"


@pytest.mark.asyncio
@pytest.mark.level0
async def test_edit_task_owned_by_departed_human_agent_is_allowed(built_team, db):
    from openjiuwen.agent_teams.tools.locales import make_translator
    from openjiuwen.agent_teams.tools.team_tools import UpdateTaskTool

    await _create_and_assign(built_team, db, "t-gone", HUMAN_AGENT_MEMBER_NAME)
    await _depart(built_team, HUMAN_AGENT_MEMBER_NAME, MemberStatus.SHUTDOWN_REQUESTED)

    tool = UpdateTaskTool(built_team, make_translator("cn"))
    out = await tool.invoke({"task_id": "t-gone", "title": "retargeted"})
    assert out.success is True, out.error
    assert (await built_team.task_manager.get("t-gone")).title == "retargeted"


@pytest.mark.asyncio
@pytest.mark.level0
async def test_lock_still_holds_for_human_agent_that_only_paused(built_team, db):
    """Only departure lifts the lock — an idle human is still on the team.

    PAUSED / STOPPED / ERROR members are expected back, so their in-flight work
    stays protected. Narrowing the lock must not widen into "any non-running
    human".
    """
    from openjiuwen.agent_teams.tools.locales import make_translator
    from openjiuwen.agent_teams.tools.team_tools import UpdateTaskTool

    await _create_and_assign(built_team, db, "t-paused", HUMAN_AGENT_MEMBER_NAME)
    await db.member.update_member_status(HUMAN_AGENT_MEMBER_NAME, "hitt_team", MemberStatus.READY.value)
    await db.member.update_member_status(HUMAN_AGENT_MEMBER_NAME, "hitt_team", MemberStatus.PAUSED.value)

    tool = UpdateTaskTool(built_team, make_translator("cn"))
    out = await tool.invoke({"task_id": "t-paused", "status": "cancelled"})
    assert out.success is False
    assert (await built_team.task_manager.get("t-paused")).status == TaskStatus.IN_PROGRESS.value


@pytest.mark.asyncio
@pytest.mark.level0
async def test_backend_live_human_agent_probes_exclude_departed(built_team):
    """``is_human_agent`` stays role-only; the live probes drop the departed."""
    assert await built_team.is_human_agent(HUMAN_AGENT_MEMBER_NAME) is True
    assert await built_team.is_live_human_agent(HUMAN_AGENT_MEMBER_NAME) is True
    assert await built_team.live_human_agent_names() == frozenset({HUMAN_AGENT_MEMBER_NAME})

    await _depart(built_team, HUMAN_AGENT_MEMBER_NAME, MemberStatus.SHUTDOWN_REQUESTED)

    assert await built_team.is_human_agent(HUMAN_AGENT_MEMBER_NAME) is True
    assert await built_team.is_live_human_agent(HUMAN_AGENT_MEMBER_NAME) is False
    assert await built_team.live_human_agent_names() == frozenset()
    assert await built_team.human_agent_names() == frozenset({HUMAN_AGENT_MEMBER_NAME})


# ---------------------------------------------------------------------------
# Message auto-read
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.level0
async def test_direct_message_to_human_agent_stays_unread(built_team, db):
    """Messages addressed to a human-agent must remain unread on write.

    Human agents share the polling mailbox path with teammates — the
    coordination MessageHandler drains unread messages and feeds them
    into the avatar's DeepAgent via deliver_input. Auto-marking on write
    used to pre-empt that path and prevent delivery; see
    F_20_human-agent-mailbox-unread-flip.
    """
    mm = built_team.message_manager
    msg_id = await mm.send_message(
        content="please review",
        to_member_name=HUMAN_AGENT_MEMBER_NAME,
    )
    assert msg_id is not None
    messages = await mm.get_messages(to_member_name=HUMAN_AGENT_MEMBER_NAME)
    assert len(messages) == 1
    assert messages[0].is_read is False


@pytest.mark.asyncio
@pytest.mark.level0
async def test_direct_message_to_regular_member_is_unread(team_backend, db):
    # Register a non-human member first.
    await team_backend.build_team(
        display_name="plain",
        desc="t",
        leader_display_name="Leader",
        leader_desc="p",
        overrides=CapabilityOverrides(enable_hitt=False),
    )
    from openjiuwen.core.single_agent.schema.agent_card import AgentCard

    await team_backend.spawn_member(
        member_name="dev-1",
        display_name="Dev",
        agent_card=AgentCard(name="Dev"),
    )
    msg_id = await team_backend.message_manager.send_message(
        content="hi",
        to_member_name="dev-1",
    )
    assert msg_id is not None
    messages = await team_backend.message_manager.get_messages(to_member_name="dev-1")
    assert len(messages) == 1
    assert messages[0].is_read is False


@pytest.mark.asyncio
@pytest.mark.level0
async def test_broadcast_to_human_agent_stays_unread(built_team, db):
    """Broadcasts to a human-agent must remain unread on write.

    Same rationale as the direct-message test — the polling mailbox path
    is what delivers broadcasts into the avatar's DeepAgent. See
    F_20_human-agent-mailbox-unread-flip.
    """
    mm = built_team.message_manager
    msg_id = await mm.broadcast_message(content="global announcement")
    assert msg_id is not None
    unread = await mm.get_broadcast_messages(
        member_name=HUMAN_AGENT_MEMBER_NAME,
        unread_only=True,
    )
    assert len(unread) == 1
    assert unread[0].message_id == msg_id


# ---------------------------------------------------------------------------
# Interaction inboxes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.level0
async def test_user_inbox_direct_writes_as_user(team_backend, db):
    await team_backend.build_team(
        display_name="t",
        desc="t",
        leader_display_name="Leader",
        leader_desc="p",
    )
    from openjiuwen.core.single_agent.schema.agent_card import AgentCard

    await team_backend.spawn_member(
        member_name="alice",
        display_name="Alice",
        agent_card=AgentCard(name="Alice"),
    )
    inbox = UserInbox(team_backend.message_manager)
    msg_id = await inbox.direct("alice", "look at this")
    assert msg_id is not None
    stored = await team_backend.message_manager.get_messages(to_member_name="alice")
    assert len(stored) == 1
    assert stored[0].from_member_name == USER_PSEUDO_MEMBER_NAME


@pytest.mark.asyncio
@pytest.mark.level0
async def test_user_inbox_broadcast_writes_as_user(team_backend, db):
    await team_backend.build_team(
        display_name="t",
        desc="t",
        leader_display_name="Leader",
        leader_desc="p",
    )
    inbox = UserInbox(team_backend.message_manager)
    msg_id = await inbox.broadcast("everyone read this")
    assert msg_id is not None
    broadcasts = await team_backend.message_manager.get_broadcast_messages(member_name="team_leader")
    assert any(m.from_member_name == USER_PSEUDO_MEMBER_NAME for m in broadcasts)


@pytest.mark.asyncio
@pytest.mark.level0
async def test_human_agent_inbox_raises_when_hitt_off(team_backend, db):
    await team_backend.build_team(
        display_name="t",
        desc="t",
        leader_display_name="Leader",
        leader_desc="p",
        overrides=CapabilityOverrides(enable_hitt=False),
    )
    inbox = HumanAgentInbox(team_backend, team_backend.message_manager)
    with pytest.raises(HumanAgentNotEnabledError):
        await inbox.send("hi")


@pytest.mark.asyncio
@pytest.mark.level0
async def test_human_agent_inbox_sends_as_human_agent(built_team, db):
    inbox = HumanAgentInbox(built_team, built_team.message_manager)
    msg_id = await inbox.send("on it", to="team_leader")
    assert msg_id is not None
    stored = await built_team.message_manager.get_messages(to_member_name="team_leader")
    assert any(m.from_member_name == HUMAN_AGENT_MEMBER_NAME for m in stored)


# ---------------------------------------------------------------------------
# Multiple human-agent members
# ---------------------------------------------------------------------------


def _multi_human_spec() -> TeamAgentSpec:
    """Two distinct human members declared via predefined_members."""
    agents = {"leader": DeepAgentSpec()}
    return TeamAgentSpec(
        agents=agents,
        team_name="multi_hitt_team",
        predefined_members=[
            TeamMemberSpec(
                member_name="human_designer",
                display_name="Designer",
                role_type=TeamRole.HUMAN_AGENT,
                desc="Visual designer",
            ),
            TeamMemberSpec(
                member_name="human_pm",
                display_name="Product Manager",
                role_type=TeamRole.HUMAN_AGENT,
                desc="PM",
            ),
        ],
    )


@pytest.mark.level0
def test_multi_human_spec_validates():
    """Multiple role=HUMAN_AGENT members with custom names pass validation."""
    spec = _multi_human_spec()
    spec._validate_reserved_names()  # must not raise


@pytest.mark.level0
def test_multi_human_spec_with_enable_hitt_passes_consistency():
    """Multi-human declaration validates fine; the framework no longer mutates the roster."""
    spec = _multi_human_spec()
    spec.enable_hitt = True
    before = {m.member_name for m in spec.predefined_members}
    spec._validate_hitt_consistency()
    after = {m.member_name for m in spec.predefined_members}
    assert after == before
    # The default "human_agent" must NOT appear alongside the two customs.
    assert HUMAN_AGENT_MEMBER_NAME not in after


@pytest_asyncio.fixture
async def multi_human_backend(db, messager):
    backend = TeamBackend(
        team_name="multi_hitt_team",
        member_name="team_leader",
        is_leader=True,
        db=db,
        messager=messager,
        predefined_members=[
            TeamMemberSpec(
                member_name="human_designer",
                display_name="Designer",
                role_type=TeamRole.HUMAN_AGENT,
                desc="Visual designer",
            ),
            TeamMemberSpec(
                member_name="human_pm",
                display_name="PM",
                role_type=TeamRole.HUMAN_AGENT,
                desc="Product",
            ),
        ],
        enable_hitt=True,
    )
    await backend.build_team(
        display_name="Multi",
        desc="t",
        leader_display_name="Leader",
        leader_desc="p",
    )
    yield backend


@pytest.mark.asyncio
@pytest.mark.level0
async def test_build_team_registers_every_declared_human_member(multi_human_backend, db):
    assert multi_human_backend.hitt_enabled() is True
    assert await multi_human_backend.is_human_agent("human_designer") is True
    assert await multi_human_backend.is_human_agent("human_pm") is True
    assert await multi_human_backend.is_human_agent("team_leader") is False
    # Both must be persisted as UNSTARTED members so the leader's
    # standard startup sweep brings up a real DeepAgent for each.
    for name in ("human_designer", "human_pm"):
        member = await db.member.get_member(name, "multi_hitt_team")
        assert member is not None
        assert member.status == MemberStatus.UNSTARTED.value


@pytest.mark.asyncio
@pytest.mark.level0
async def test_direct_message_to_every_human_member_stays_unread(multi_human_backend, db):
    """send_message to any declared human member must stay unread on write."""
    mm = multi_human_backend.message_manager
    for name in ("human_designer", "human_pm"):
        msg_id = await mm.send_message(content=f"hi {name}", to_member_name=name)
        assert msg_id is not None
        messages = await mm.get_messages(to_member_name=name)
        assert not any(m.is_read for m in messages if m.to_member_name == name)


@pytest.mark.asyncio
@pytest.mark.level0
async def test_broadcast_to_every_human_member_stays_unread(
    multi_human_backend,
):
    """Broadcast must remain unread for every human member on write."""
    mm = multi_human_backend.message_manager
    msg_id = await mm.broadcast_message(content="hello team")
    assert msg_id is not None
    for name in ("human_designer", "human_pm"):
        unread = await mm.get_broadcast_messages(member_name=name, unread_only=True)
        assert len(unread) == 1
        assert unread[0].message_id == msg_id


@pytest.mark.asyncio
@pytest.mark.level0
async def test_task_lock_per_human_member(multi_human_backend, db):
    """Each human member locks its own tasks; unrelated tasks stay mutable."""
    from openjiuwen.agent_teams.tools.locales import make_translator
    from openjiuwen.agent_teams.tools.team_tools import UpdateTaskTool

    await _create_and_assign(multi_human_backend, db, "t-designer", "human_designer")
    await _create_and_assign(multi_human_backend, db, "t-pm", "human_pm")
    tool = UpdateTaskTool(multi_human_backend, make_translator("en"))

    out_designer = await tool.invoke({"task_id": "t-designer", "status": "cancelled"})
    assert out_designer.success is False
    out_pm = await tool.invoke({"task_id": "t-pm", "assignee": "team_leader"})
    assert out_pm.success is False

    designer_task = await multi_human_backend.task_manager.get("t-designer")
    pm_task = await multi_human_backend.task_manager.get("t-pm")
    assert designer_task.assignee == "human_designer"
    assert pm_task.assignee == "human_pm"


@pytest.mark.asyncio
@pytest.mark.level0
async def test_cancel_all_preserves_all_human_members(multi_human_backend, db):
    """Batch cancel must preserve tasks held by ANY human member."""
    from openjiuwen.agent_teams.tools.locales import make_translator
    from openjiuwen.agent_teams.tools.team_tools import UpdateTaskTool

    await _create_and_assign(multi_human_backend, db, "t-designer", "human_designer")
    await _create_and_assign(multi_human_backend, db, "t-pm", "human_pm")
    await multi_human_backend.task_manager.add(title="open", content="c", task_id="t-open")

    tool = UpdateTaskTool(multi_human_backend, make_translator("en"))
    out = await tool.invoke({"task_id": "*", "status": "cancelled"})
    assert out.success is True

    assert (await multi_human_backend.task_manager.get("t-designer")).status == TaskStatus.IN_PROGRESS.value
    assert (await multi_human_backend.task_manager.get("t-pm")).status == TaskStatus.IN_PROGRESS.value
    assert (await multi_human_backend.task_manager.get("t-open")).status == TaskStatus.CANCELLED.value


@pytest.mark.asyncio
@pytest.mark.level0
async def test_cancel_all_skips_only_human_members_still_on_the_team(multi_human_backend, db):
    """Batch cancel preserves a live human's task and sweeps a departed one's."""
    from openjiuwen.agent_teams.tools.locales import make_translator
    from openjiuwen.agent_teams.tools.team_tools import UpdateTaskTool

    await _create_and_assign(multi_human_backend, db, "t-designer", "human_designer")
    await _create_and_assign(multi_human_backend, db, "t-pm", "human_pm")
    await _depart(multi_human_backend, "human_designer", MemberStatus.SHUTDOWN_REQUESTED)

    tool = UpdateTaskTool(multi_human_backend, make_translator("en"))
    out = await tool.invoke({"task_id": "*", "status": "cancelled"})
    assert out.success is True

    assert (await multi_human_backend.task_manager.get("t-designer")).status == TaskStatus.CANCELLED.value
    assert (await multi_human_backend.task_manager.get("t-pm")).status == TaskStatus.IN_PROGRESS.value


@pytest.mark.asyncio
@pytest.mark.level0
async def test_human_agent_inbox_requires_sender_on_multi_team(multi_human_backend):
    """Omitting sender is fine (defaults to first registered), but bogus
    senders must raise UnknownHumanAgentError."""
    from openjiuwen.agent_teams.interaction import UnknownHumanAgentError

    inbox = HumanAgentInbox(multi_human_backend, multi_human_backend.message_manager)
    with pytest.raises(UnknownHumanAgentError):
        await inbox.send("spoofing", to="team_leader", sender="ghost")


@pytest.mark.asyncio
@pytest.mark.level0
async def test_human_agent_inbox_posts_under_chosen_sender(multi_human_backend):
    """Explicit sender lets the caller speak as a specific human member."""
    inbox = HumanAgentInbox(multi_human_backend, multi_human_backend.message_manager)
    await inbox.send("ok", to="team_leader", sender="human_pm")
    stored = await multi_human_backend.message_manager.get_messages(to_member_name="team_leader")
    assert any(m.from_member_name == "human_pm" for m in stored)


# ---------------------------------------------------------------------------
# Rail HITT section (contract only; the human roster lives in team_members)
# ---------------------------------------------------------------------------


@pytest.mark.level0
def test_hitt_section_none_when_hitt_disabled():
    assert build_team_hitt_section(role=TeamRole.LEADER, hitt_enabled=False, language="cn") is None


@pytest.mark.level0
def test_hitt_section_leader_mentions_lock_rules():
    section = build_team_hitt_section(role=TeamRole.LEADER, hitt_enabled=True, language="cn")
    assert section is not None
    body = section.content["cn"]
    # Must spell out the ban on plain-text + the cancel/reassign lock.
    assert "send_message" in body
    assert "不能" in body or "禁止" in body
    # The roster is not inlined — the contract points at the [human] tag in
    # the unified team_members roster.
    assert "[human]" in body
    assert "team_members" in body
    assert "注册的人类成员" not in body


@pytest.mark.level0
def test_hitt_section_human_agent_describes_constrained_tools():
    section = build_team_hitt_section(
        role=TeamRole.HUMAN_AGENT,
        hitt_enabled=True,
        language="en",
        self_member_name=HUMAN_AGENT_MEMBER_NAME,
    )
    assert section is not None
    body = section.content["en"]
    assert "send_message" in body
    assert "claim_task" in body or "do not" in body.lower()


@pytest.mark.level0
def test_human_agent_role_section_binds_send_message_to_controller_relay_cn():
    """human_agent has send_message, but its role policy must bind it to
    controller-issued relay instructions and forbid autonomous use.

    The channel rules live in the role section (``human_agent_policy``),
    not the HITT section — HITT owns only the silence constraint on
    ``for="controller"`` notifications.
    """
    section = build_team_role_section(role=TeamRole.HUMAN_AGENT, language="cn")
    body = section.content["cn"]
    assert "`send_message`" in body
    assert "转告" in body
    assert "仅当" in body


@pytest.mark.level0
def test_human_agent_role_section_binds_send_message_to_controller_relay_en():
    """English mirror of the controller-driven send_message constraint."""
    section = build_team_role_section(role=TeamRole.HUMAN_AGENT, language="en")
    body = section.content["en"]
    assert "`send_message`" in body
    assert "relay" in body
    assert "only when" in body


@pytest.mark.level0
def test_human_agent_role_section_replies_to_controller_in_plain_text_cn():
    """Regression guard for the avatar answering its controller by
    messaging ``user``.

    The avatar's controller and the team's ``user`` are two different real
    people. The teammate policy makes ``send_message(to="user")`` the
    mandatory reply channel; handing that contract to an avatar routed
    every controller reply to the wrong person. The avatar policy must
    instead say the controller reads plain text output.
    """
    section = build_team_role_section(role=TeamRole.HUMAN_AGENT, language="cn")
    body = section.content["cn"]
    assert "纯文本输出" in body
    assert "控制者不是 user" in body
    # The teammate "must reply to user" clause must not reach the avatar.
    assert "必须**用 `send_message(to=\"user\")` 作答" not in body


@pytest.mark.level0
def test_human_agent_role_section_replies_to_controller_in_plain_text_en():
    """English mirror of the plain-text-to-controller contract."""
    section = build_team_role_section(role=TeamRole.HUMAN_AGENT, language="en")
    body = section.content["en"]
    assert "plain text output" in body
    assert "controller is not user" in body


@pytest.mark.level0
def test_human_agent_role_section_is_not_the_teammate_policy():
    """HUMAN_AGENT must not be served the teammate role policy.

    Falling through to it is what put the "you must reply to user via
    send_message" clause into the avatar's prompt in the first place.
    """
    avatar = build_team_role_section(role=TeamRole.HUMAN_AGENT, language="cn").content["cn"]
    teammate = build_team_role_section(role=TeamRole.TEAMMATE, language="cn").content["cn"]
    assert avatar != teammate
    assert "你是 Teammate" not in avatar
    # No execution-mode line either: an avatar never plans or claims work.
    assert "执行模式" not in avatar


@pytest.mark.level0
def test_hitt_section_human_agent_tells_self_apart():
    """The human-agent contract injects the avatar's own member_name."""
    section = build_team_hitt_section(
        role=TeamRole.HUMAN_AGENT,
        hitt_enabled=True,
        language="cn",
        self_member_name="human_pm",
    )
    assert section is not None
    body = section.content["cn"]
    assert "human_pm" in body


@pytest.mark.level0
def test_hitt_section_human_agent_strictly_forbids_autonomous_behavior_cn():
    """Avatar prompt must spell out the strict prohibition on autonomous
    replies and autonomous behavior when team event notifications land.

    Regression guard: without the explicit "严格禁止" framing the avatar
    LLM drifts into autonomous send_message / member_complete_task when
    it sees something that looks reply-shaped or task-shaped in its input.
    """
    section = build_team_hitt_section(
        role=TeamRole.HUMAN_AGENT,
        hitt_enabled=True,
        language="cn",
        self_member_name=HUMAN_AGENT_MEMBER_NAME,
    )
    assert section is not None
    body = section.content["cn"]
    assert '<team-inbound for="controller">' in body
    assert 'kind="task-assigned"' in body
    assert "严格禁止" in body
    assert "send_message" in body
    assert "member_complete_task" in body


@pytest.mark.level0
def test_hitt_section_human_agent_strictly_forbids_autonomous_behavior_en():
    """English mirror of the strict-prohibition guard."""
    section = build_team_hitt_section(
        role=TeamRole.HUMAN_AGENT,
        hitt_enabled=True,
        language="en",
        self_member_name=HUMAN_AGENT_MEMBER_NAME,
    )
    assert section is not None
    body = section.content["en"]
    assert '<team-inbound for="controller">' in body
    assert 'kind="task-assigned"' in body
    assert "strictly forbidden" in body
    assert "send_message" in body
    assert "member_complete_task" in body


@pytest.mark.level0
def test_hitt_section_teammate_default_is_anonymous_cn():
    """Default (expose_human_agents_to_teammates=False): teammate gets the
    role-neutral guidance with no roster reference and no "真实人类" label, so
    peer role (teammate vs human_agent) never leaks into a teammate's prompt.
    """
    section = build_team_hitt_section(role=TeamRole.TEAMMATE, hitt_enabled=True, language="cn")
    assert section is not None
    body = section.content["cn"]
    assert "send_message" in body
    assert "真实人类" not in body
    assert "[human]" not in body


@pytest.mark.level0
def test_hitt_section_teammate_default_is_anonymous_en():
    """English mirror of the teammate-default-anonymous guard."""
    section = build_team_hitt_section(role=TeamRole.TEAMMATE, hitt_enabled=True, language="en")
    assert section is not None
    body = section.content["en"]
    assert "send_message" in body
    assert "real humans" not in body.lower()
    assert "[human]" not in body


@pytest.mark.level0
def test_hitt_section_teammate_with_expose_flag_points_to_human_tag_cn():
    """expose_human_agents_to_teammates=True selects the roster-aware variant:
    it names the "真实人类" label and points at the [human] tag, but still does
    NOT inline any member_name (those live in the team_members roster).
    """
    section = build_team_hitt_section(
        role=TeamRole.TEAMMATE,
        hitt_enabled=True,
        language="cn",
        expose_human_agents_to_teammates=True,
    )
    assert section is not None
    body = section.content["cn"]
    assert "真实人类" in body
    assert "[human]" in body
    assert "send_message" in body


@pytest.mark.level0
def test_hitt_section_teammate_with_expose_flag_points_to_human_tag_en():
    """English mirror of the teammate-expose-flag guard."""
    section = build_team_hitt_section(
        role=TeamRole.TEAMMATE,
        hitt_enabled=True,
        language="en",
        expose_human_agents_to_teammates=True,
    )
    assert section is not None
    body = section.content["en"]
    assert "real humans" in body.lower()
    assert "[human]" in body
    assert "send_message" in body


@pytest.mark.level0
def test_hitt_section_expose_flag_does_not_affect_leader_or_human_agent():
    """The expose flag is teammate-only: leader and human_agent
    branches must produce the same content with or without it.
    """
    leader_off = build_team_hitt_section(
        role=TeamRole.LEADER, hitt_enabled=True, language="cn", expose_human_agents_to_teammates=False
    )
    leader_on = build_team_hitt_section(
        role=TeamRole.LEADER, hitt_enabled=True, language="cn", expose_human_agents_to_teammates=True
    )
    assert leader_off is not None and leader_on is not None
    assert leader_off.content["cn"] == leader_on.content["cn"]

    human_off = build_team_hitt_section(
        role=TeamRole.HUMAN_AGENT,
        hitt_enabled=True,
        language="cn",
        self_member_name="human_pm",
        expose_human_agents_to_teammates=False,
    )
    human_on = build_team_hitt_section(
        role=TeamRole.HUMAN_AGENT,
        hitt_enabled=True,
        language="cn",
        self_member_name="human_pm",
        expose_human_agents_to_teammates=True,
    )
    assert human_off is not None and human_on is not None
    assert human_off.content["cn"] == human_on.content["cn"]


# ---------------------------------------------------------------------------
# Reserved-name exports sanity
# ---------------------------------------------------------------------------


@pytest.mark.level0
def test_reserved_member_names_set_content():
    assert HUMAN_AGENT_MEMBER_NAME in RESERVED_MEMBER_NAMES
    assert USER_PSEUDO_MEMBER_NAME in RESERVED_MEMBER_NAMES
    assert "team_leader" in RESERVED_MEMBER_NAMES


# ---------------------------------------------------------------------------
# _resolve_team_mode — non-human predefined members derive "hybrid";
# HUMAN_AGENT-only rosters stay "default"
# ---------------------------------------------------------------------------


@pytest.mark.level0
def test_resolve_team_mode_default_when_no_predefined():
    from openjiuwen.agent_teams.agent.agent_configurator import _resolve_team_mode

    spec = _minimal_spec()
    assert _resolve_team_mode(spec) == "default"


@pytest.mark.level0
def test_resolve_team_mode_ignores_human_agent_in_predefined():
    """Predefined HUMAN_AGENT alone must NOT trigger predefined mode."""
    from openjiuwen.agent_teams.agent.agent_configurator import _resolve_team_mode

    pre = TeamMemberSpec(
        member_name=HUMAN_AGENT_MEMBER_NAME,
        display_name="H",
        role_type=TeamRole.HUMAN_AGENT,
        desc="x",
    )
    spec = _minimal_spec(enable_hitt=True, predefined_members=[pre])
    assert _resolve_team_mode(spec) == "default"


@pytest.mark.level0
def test_resolve_team_mode_hybrid_when_non_human_member():
    """A regular teammate in predefined_members derives hybrid mode."""
    from openjiuwen.agent_teams.agent.agent_configurator import _resolve_team_mode

    pre = TeamMemberSpec(
        member_name="dev_1",
        display_name="Dev",
        role_type=TeamRole.TEAMMATE,
        desc="x",
    )
    spec = _minimal_spec(predefined_members=[pre])
    assert _resolve_team_mode(spec) == "hybrid"


@pytest.mark.level0
def test_resolve_team_mode_hybrid_with_mixed_roster():
    """A mixed roster (human + teammate) still resolves to hybrid."""
    from openjiuwen.agent_teams.agent.agent_configurator import _resolve_team_mode

    spec = _minimal_spec(
        enable_hitt=True,
        predefined_members=[
            TeamMemberSpec(
                member_name=HUMAN_AGENT_MEMBER_NAME,
                display_name="H",
                role_type=TeamRole.HUMAN_AGENT,
                desc="x",
            ),
            TeamMemberSpec(
                member_name="dev_1",
                display_name="Dev",
                role_type=TeamRole.TEAMMATE,
                desc="x",
            ),
        ],
    )
    assert _resolve_team_mode(spec) == "hybrid"


@pytest.mark.level0
def test_resolve_team_mode_explicit_predefined_overrides_derivation():
    """An explicit team_mode is honored verbatim, never re-derived."""
    from openjiuwen.agent_teams.agent.agent_configurator import _resolve_team_mode

    pre = TeamMemberSpec(
        member_name="dev_1",
        display_name="Dev",
        role_type=TeamRole.TEAMMATE,
        desc="x",
    )
    spec = _minimal_spec(predefined_members=[pre], team_mode="predefined")
    assert _resolve_team_mode(spec) == "predefined"


# ---------------------------------------------------------------------------
# hitt_enabled() now reflects the runtime effective flag (not the roster)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.level0
async def test_hitt_enabled_reflects_capability_not_roster(db, messager):
    """A backend with enable_hitt=True reports hitt_enabled=True even before any human is spawned."""
    backend = TeamBackend(
        team_name="cap_team",
        member_name="team_leader",
        is_leader=True,
        db=db,
        messager=messager,
        enable_hitt=True,
    )
    assert backend.hitt_enabled() is True
    assert await backend.human_agent_names() == frozenset()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_hitt_enabled_false_when_capability_disabled(db, messager):
    backend = TeamBackend(
        team_name="cap_team_off",
        member_name="team_leader",
        is_leader=True,
        db=db,
        messager=messager,
    )
    assert backend.hitt_enabled() is False


# ---------------------------------------------------------------------------
# Passive human members (r2) — READY birth, family queries, task assignment,
# locks, shutdown. The avatar-free flavor of the human member: it may hold and
# complete tasks via the tool-call passthrough, so the HITT task locks guard it
# exactly as they guard an avatar.
# ---------------------------------------------------------------------------


@pytest.mark.level0
def test_enable_hitt_false_with_passive_predefined_raises():
    """Spec.enable_hitt=False with a PASSIVE_HUMAN predefined is a misconfiguration."""
    pre = TeamMemberSpec(
        member_name="passive-pm",
        display_name="PM",
        role_type=TeamRole.PASSIVE_HUMAN,
        desc="Real human on an external channel",
    )
    spec = _minimal_spec(enable_hitt=False, predefined_members=[pre])
    from openjiuwen.core.common.exception.errors import BaseError

    with pytest.raises(BaseError, match="enable_hitt=False"):
        spec._validate_hitt_consistency()


@pytest.mark.level0
def test_enable_hitt_true_with_passive_predefined_passes():
    pre = TeamMemberSpec(
        member_name="passive-pm",
        display_name="PM",
        role_type=TeamRole.PASSIVE_HUMAN,
        desc="Real human on an external channel",
    )
    spec = _minimal_spec(enable_hitt=True, predefined_members=[pre])
    spec._validate_hitt_consistency()  # must not raise


@pytest.mark.asyncio
@pytest.mark.level0
async def test_spawn_passive_human_registers_ready(db, messager):
    backend = TeamBackend(
        team_name="passive_reg_team",
        member_name="team_leader",
        is_leader=True,
        db=db,
        messager=messager,
        enable_hitt=True,
    )
    await backend.build_team(
        display_name="T",
        desc="t",
        leader_display_name="Leader",
        leader_desc="p",
    )
    result = await backend.spawn_passive_human(member_name="pm-1", display_name="PM")
    assert result.ok, result.reason

    member = await db.member.get_member("pm-1", "passive_reg_team")
    assert member is not None
    # READY from birth — the startup sweep (UNSTARTED-only) must never pick
    # this member up, and no recovery path may spawn a runtime for it.
    assert member.status == MemberStatus.READY.value
    assert member.role == TeamRole.PASSIVE_HUMAN.value
    assert await backend.is_passive_human("pm-1") is True
    assert await backend.is_human_agent("pm-1") is True  # family probe covers both


@pytest.mark.asyncio
@pytest.mark.level0
async def test_spawn_passive_human_refused_without_hitt(db, messager):
    backend = TeamBackend(
        team_name="passive_nohitt_team",
        member_name="team_leader",
        is_leader=True,
        db=db,
        messager=messager,
    )
    await backend.build_team(
        display_name="T",
        desc="t",
        leader_display_name="Leader",
        leader_desc="p",
    )
    result = await backend.spawn_passive_human(member_name="pm-1", display_name="PM")
    assert not result.ok
    assert "HITT" in result.reason


@pytest.mark.asyncio
@pytest.mark.level0
async def test_build_team_predefined_passive_registered(db, messager):
    backend = TeamBackend(
        team_name="passive_pre_team",
        member_name="team_leader",
        is_leader=True,
        db=db,
        messager=messager,
        predefined_members=[
            TeamMemberSpec(
                member_name="pm-1",
                display_name="PM",
                role_type=TeamRole.PASSIVE_HUMAN,
                desc="d",
            ),
        ],
        enable_hitt=True,
    )
    await backend.build_team(
        display_name="T",
        desc="t",
        leader_display_name="Leader",
        leader_desc="p",
    )
    member = await db.member.get_member("pm-1", "passive_pre_team")
    assert member is not None
    assert member.status == MemberStatus.READY.value
    assert member.role == TeamRole.PASSIVE_HUMAN.value
    # Family queries enumerate the passive flavor too.
    assert "pm-1" in await backend.human_agent_names()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_task_assignment_to_passive_member_succeeds(built_team, db):
    """r2 reversal: a passive member is a valid assignee — the human completes
    the work through the tool-call passthrough."""
    from openjiuwen.agent_teams.tools.locales import make_translator
    from openjiuwen.agent_teams.tools.team_tools import TaskCreateTool

    await built_team.spawn_passive_human(member_name="pm-1", display_name="PM")
    tool = TaskCreateTool(built_team, make_translator("cn"))
    out = await tool.invoke(
        {
            "tasks": [
                {
                    "task_id": "t-passive",
                    "title": "sign the contract",
                    "content": "review and sign",
                    "assignee": "pm-1",
                }
            ]
        }
    )
    assert out.success, out.error
    task = await built_team.task_manager.get("t-passive")
    assert task.assignee == "pm-1"


@pytest.mark.asyncio
@pytest.mark.level0
async def test_cancel_task_owned_by_passive_is_refused(built_team, db):
    """The HITT task lock guards the passive flavor too — same protection as
    an avatar: a live human's active task is leader-immutable."""
    from openjiuwen.agent_teams.tools.locales import make_translator
    from openjiuwen.agent_teams.tools.team_tools import UpdateTaskTool

    await built_team.spawn_passive_human(member_name="pm-1", display_name="PM")
    await _create_and_assign(built_team, db, "t-p", "pm-1")
    tool = UpdateTaskTool(built_team, make_translator("cn"))
    out = await tool.invoke({"task_id": "t-p", "status": "cancelled"})
    assert out.success is False
    assert "人类成员" in out.error
    task = await built_team.task_manager.get("t-p")
    assert task.status == TaskStatus.IN_PROGRESS.value
    assert task.assignee == "pm-1"


@pytest.mark.asyncio
@pytest.mark.level0
async def test_cancel_all_preserves_passive_claimed_task(built_team, db):
    await built_team.spawn_passive_human(member_name="pm-1", display_name="PM")
    await _create_and_assign(built_team, db, "t-p-keep", "pm-1")
    await built_team.task_manager.add(title="open", content="c", task_id="t-p-open")

    from openjiuwen.agent_teams.tools.locales import make_translator
    from openjiuwen.agent_teams.tools.team_tools import UpdateTaskTool

    tool = UpdateTaskTool(built_team, make_translator("cn"))
    out = await tool.invoke({"task_id": "*", "status": "cancelled"})
    assert out.success is True

    preserved = await built_team.task_manager.get("t-p-keep")
    released = await built_team.task_manager.get("t-p-open")
    assert preserved.status == TaskStatus.IN_PROGRESS.value
    assert released.status == TaskStatus.CANCELLED.value


@pytest.mark.asyncio
@pytest.mark.level0
async def test_shutdown_member_passive_lands_directly_in_shutdown(built_team, db):
    """No two-phase REQUESTED dance: nothing consumes MEMBER_SHUTDOWN for a
    passive member, so the row must land in the terminal state directly."""
    await built_team.spawn_passive_human(member_name="pm-1", display_name="PM")
    result = await built_team.shutdown_member("pm-1")
    assert result.ok, result.reason
    member = await db.member.get_member("pm-1", "hitt_team")
    assert member.status == MemberStatus.SHUTDOWN.value


@pytest.mark.asyncio
@pytest.mark.level0
async def test_shutdown_member_passive_with_active_task_refused(built_team, db):
    """The live-human active-task guard covers the passive flavor: shutting
    the member down would orphan work only the human can release."""
    await built_team.spawn_passive_human(member_name="pm-1", display_name="PM")
    await _create_and_assign(built_team, db, "t-busy", "pm-1")
    result = await built_team.shutdown_member("pm-1")
    assert not result.ok
    # force bypasses the guard (leader's explicit recourse)
    forced = await built_team.shutdown_member("pm-1", force=True)
    assert forced.ok
    member = await db.member.get_member("pm-1", "hitt_team")
    assert member.status == MemberStatus.SHUTDOWN.value


@pytest.mark.asyncio
@pytest.mark.level0
async def test_respawn_human_agent_after_shutdown(built_team, db):
    """Re-spawning a shut-down human member under the same name succeeds (issue #7590).

    A SHUTDOWN human member's row is kept for history, blocking re-spawn
    under the same name. spawn_member now clears the stale row first,
    so the same name can be re-created cleanly (delete + re-create, not
    revive — B_10 forbids flipping SHUTDOWN back to UNSTARTED).
    """
    backend = built_team
    # Spawn an extra human member (the "小学生" seat).
    result = await backend.spawn_human_agent(member_name="student-1", display_name="Student")
    assert result.ok, result.reason
    member = await db.member.get_member("student-1", "hitt_team")
    assert member is not None
    assert member.role == TeamRole.HUMAN_AGENT.value

    # Simulate the post-shutdown terminal state (the two-phase flow lands here
    # after round-end). The test focuses on re-spawn behavior, not the
    # shutdown flow itself.
    await db.member.update_member_status(
        "student-1", "hitt_team", MemberStatus.SHUTDOWN.value,
    )
    assert (await db.member.get_member("student-1", "hitt_team")).status == MemberStatus.SHUTDOWN.value

    # Re-spawn under the same name — should succeed, not "already exists".
    result = await backend.spawn_human_agent(member_name="student-1", display_name="Student reborn")
    assert result.ok, f"re-spawn should succeed after shutdown, got: {result.reason}"
    member = await db.member.get_member("student-1", "hitt_team")
    assert member is not None
    assert member.status == MemberStatus.UNSTARTED.value
    assert member.display_name == "Student reborn"
    assert member.role == TeamRole.HUMAN_AGENT.value
