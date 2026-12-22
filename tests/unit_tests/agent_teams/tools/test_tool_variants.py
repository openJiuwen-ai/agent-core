# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for dispatch-mode tool variants.

A *variant* keeps ``ToolCard.id`` / ``name`` and swaps schema, description,
and behaviour; selection happens while ``create_team_tools`` builds its tool
dict, never inside ``invoke``. These tests pin the three things that must
hold: which tools get registered, that a variant's schema *is* its contract,
and that ``create_task(assignee_display_name=...)`` lands atomically.
"""

from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from openjiuwen.agent_teams.context import reset_session_id, set_session_id
from openjiuwen.agent_teams.messager import Messager
from openjiuwen.agent_teams.prompts import build_team_member_system_prompt
from openjiuwen.agent_teams.schema.status import MemberMode, TaskStatus
from openjiuwen.agent_teams.schema.team import ExternalCliAgentSpec, TeamRole
from openjiuwen.agent_teams.tools.database import (
    DatabaseConfig,
    DatabaseType,
    TeamDatabase,
)
from openjiuwen.agent_teams.tools.task_manager import TeamTaskManager
from openjiuwen.agent_teams.tools.team import TeamBackend
from openjiuwen.agent_teams.tools.tool_factory import create_team_tools
from openjiuwen.agent_teams.tools.tool_message import ReportToLeaderTool, SendMessageTool
from openjiuwen.agent_teams.tools.tool_task import ScheduledTaskCreateTool, TaskCreateTool
from openjiuwen.core.single_agent import AgentCard

TEAM_NAME = "variant_team"
LEADER_NAME = "team_leader"
DEV_1 = "dev-1"
DEV_2 = "dev-2"


@pytest_asyncio.fixture
async def db():
    """In-memory team DB with a leader and two teammates."""
    token = set_session_id("variant_session")
    config = DatabaseConfig(db_type=DatabaseType.SQLITE, connection_string=":memory:")
    database = TeamDatabase(config)
    try:
        await database.initialize()
        await database.team.create_team(
            team_name=TEAM_NAME,
            display_name="Variant Team",
            leader_member_name=LEADER_NAME,
        )
        for name in (LEADER_NAME, DEV_1, DEV_2):
            await database.member.create_member(
                member_name=name,
                team_name=TEAM_NAME,
                display_name=name,
                agent_card=AgentCard().model_dump_json(),
                status="READY",
                mode=MemberMode.BUILD_MODE.value,
            )
        yield database
    finally:
        reset_session_id(token)
        await database.close()


def _backend(
    db,
    member_name: str,
    is_leader: bool,
    dispatch_mode: str = "autonomous",
    *,
    all_capabilities: bool = False,
) -> TeamBackend:
    # No leader_member_name passed: a member resolves it from the team_info DB
    # row (the source of truth), exercising resolve_leader_member_name.
    return TeamBackend(
        team_name=TEAM_NAME,
        member_name=member_name,
        is_leader=is_leader,
        db=db,
        messager=AsyncMock(spec=Messager),
        dispatch_mode=dispatch_mode,
        enable_hitt=all_capabilities,
        enable_bridge=all_capabilities,
        external_cli_agents=(
            [ExternalCliAgentSpec(cli_agent="codex")]
            if all_capabilities
            else None
        ),
    )


def _tool_names(tools) -> set[str]:
    return {tool.card.name for tool in tools}


def _by_name(tools, name: str):
    return next(tool for tool in tools if tool.card.name == name)


@pytest.mark.asyncio
@pytest.mark.level0
@pytest.mark.parametrize("lang", ["cn", "en"])
@pytest.mark.parametrize("enabled", [False, True])
async def test_swarmflow_guidance_matches_registered_tool(db, lang, enabled):
    resolver = (lambda name: None) if enabled else None
    tools = create_team_tools(
        role="leader",
        agent_team=_backend(db, LEADER_NAME, True),
        lang=lang,
        swarmflow_model_resolver=resolver,
    )
    static_prompt = build_team_member_system_prompt(
        role=TeamRole.LEADER,
        member_name=LEADER_NAME,
        language=lang,
    )
    tool_names = _tool_names(tools)
    model_input = static_prompt + "\n" + "\n".join(tool.card.description for tool in tools)

    # Every always-present static section stays capability-neutral. Swarmflow
    # guidance reaches the model only through the tool description, which is
    # registered under the same resolver gate as the executable tool itself.
    assert "swarmflow" not in static_prompt.lower()
    assert ("swarmflow" in tool_names) is enabled
    assert ("swarmflow" in model_input.lower()) is enabled


@pytest.mark.asyncio
@pytest.mark.level0
async def test_debate_flags_exposed_only_by_their_declaring_variant(db):
    """Debate rounds are declaration-bounded on both ends (F_73 revision).

    The autonomous leader opens a round with ``debate_invite``; the
    autonomous teammate closes it with ``final_report``; scheduled dispatch
    exposes neither — its scheduler mails carry the handoff and no debate
    rail runs.
    """
    autonomous_leader = create_team_tools(
        role="leader",
        agent_team=_backend(db, LEADER_NAME, True),
        dispatch_mode="autonomous",
    )
    autonomous_member = create_team_tools(
        role="teammate",
        agent_team=_backend(db, DEV_1, False),
        dispatch_mode="autonomous",
    )
    scheduled_leader = create_team_tools(
        role="leader",
        agent_team=_backend(db, LEADER_NAME, True, dispatch_mode="scheduled"),
        dispatch_mode="scheduled",
    )

    leader_props = _by_name(autonomous_leader, "send_message").card.input_params["properties"]
    member_props = _by_name(autonomous_member, "send_message").card.input_params["properties"]
    scheduled_props = _by_name(scheduled_leader, "send_message").card.input_params["properties"]

    assert "debate_invite" in leader_props
    assert "final_report" not in leader_props
    assert "final_report" in member_props
    assert "debate_invite" not in member_props
    assert "debate_invite" not in scheduled_props
    assert "final_report" not in scheduled_props


# ---------------------------------------------------------------------------
# Registration differs by dispatch mode
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.level0
async def test_autonomous_member_gets_claim_task(db):
    """Autonomous members claim from the board."""
    tools = create_team_tools(role="teammate", agent_team=_backend(db, DEV_1, False))
    names = _tool_names(tools)
    assert "claim_task" in names
    assert "member_complete_task" not in names


@pytest.mark.asyncio
@pytest.mark.level0
async def test_scheduled_member_swaps_claim_for_complete(db):
    """Scheduled members never claim; they complete what the leader assigned."""
    tools = create_team_tools(
        role="teammate",
        agent_team=_backend(db, DEV_1, False),
        dispatch_mode="scheduled",
    )
    names = _tool_names(tools)
    assert "claim_task" not in names
    assert "member_complete_task" in names


@pytest.mark.asyncio
@pytest.mark.level0
async def test_unknown_dispatch_mode_fails_loudly(db):
    """An unknown dispatch mode is a KeyError, never a silent fallback."""
    with pytest.raises(KeyError):
        create_team_tools(role="teammate", agent_team=_backend(db, DEV_1, False), dispatch_mode="bogus")


# ---------------------------------------------------------------------------
# Variants keep their identity; only the schema/description change
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.level0
@pytest.mark.parametrize("dispatch_mode", ["autonomous", "scheduled"])
async def test_variants_keep_card_identity(db, dispatch_mode):
    """Downstream (permission sets, MCP, logs) keys off name/id — they must not move."""
    leader_tools = create_team_tools(
        role="leader", agent_team=_backend(db, LEADER_NAME, True), dispatch_mode=dispatch_mode
    )
    create_task = _by_name(leader_tools, "create_task")
    assert create_task.card.id == "team.create_task"

    member_tools = create_team_tools(
        role="teammate", agent_team=_backend(db, DEV_1, False), dispatch_mode=dispatch_mode
    )
    send_message = _by_name(member_tools, "send_message")
    assert send_message.card.id == "team.send_message"


@pytest.mark.asyncio
@pytest.mark.level0
@pytest.mark.parametrize("lang", ["cn", "en"])
async def test_leader_entry_tools_select_dispatch_specific_descriptions(db, lang):
    """Autonomous debate guidance must not change scheduled tool contracts."""
    backend = _backend(db, LEADER_NAME, True, all_capabilities=True)
    autonomous = {
        tool.card.name: tool.card.description
        for tool in create_team_tools(role="leader", agent_team=backend, lang=lang)
    }
    scheduled = {
        tool.card.name: tool.card.description
        for tool in create_team_tools(
            role="leader",
            agent_team=backend,
            dispatch_mode="scheduled",
            lang=lang,
        )
    }
    entry_tools = (
        "build_team",
        "spawn_teammate",
        "spawn_human_agent",
        "spawn_bridge_agent",
        "spawn_external_cli",
    )

    if lang == "cn":
        autonomous_markers = ("思辨分支", "任务协作分支")
        scheduled_forbidden = "思辨分支"
    else:
        autonomous_markers = ("Debate branch", "Task-collaboration branch")
        scheduled_forbidden = "Debate branch"

    for name in entry_tools:
        assert all(marker in autonomous[name] for marker in autonomous_markers)
        assert scheduled_forbidden not in scheduled[name]


@pytest.mark.asyncio
@pytest.mark.level0
async def test_create_task_variant_classes_and_schema(db):
    """Autonomous can pre-assign; scheduled requires owners and exposes review gates."""
    backend = _backend(db, LEADER_NAME, True)
    autonomous = _by_name(create_team_tools(role="leader", agent_team=backend), "create_task")
    scheduled = _by_name(
        create_team_tools(role="leader", agent_team=backend, dispatch_mode="scheduled"), "create_task"
    )
    assert isinstance(autonomous, TaskCreateTool)
    assert isinstance(scheduled, ScheduledTaskCreateTool)

    def node(tool):
        return tool.card.input_params["properties"]["tasks"]["items"]

    assert "assignee_display_name" in node(autonomous)["properties"]
    assert "reviewer" not in node(autonomous)["properties"]
    assert "assignee_display_name" in node(scheduled)["properties"]
    assert "max_review_rounds" not in node(autonomous)["properties"]
    assert "max_review_rounds" in node(scheduled)["properties"]
    assert "assignee_display_name" not in node(autonomous)["required"]
    assert "assignee_display_name" in node(scheduled)["required"]

    # Parameter descriptions are shared: same locale key, same string.
    assert (
        node(autonomous)["properties"]["title"]["description"]
        == node(scheduled)["properties"]["title"]["description"]
    )


@pytest.mark.asyncio
@pytest.mark.level0
async def test_send_message_variant_narrows_to_enum(db):
    """Scheduled members see two recipients and no anyOf — schema is the contract."""
    leader_tools = create_team_tools(
        role="leader", agent_team=_backend(db, LEADER_NAME, True), dispatch_mode="scheduled"
    )
    leader_send = _by_name(leader_tools, "send_message")
    assert isinstance(leader_send, SendMessageTool)
    assert "anyOf" in leader_send.card.input_params["properties"]["to"]

    member_tools = create_team_tools(
        role="teammate", agent_team=_backend(db, DEV_1, False), dispatch_mode="scheduled"
    )
    member_send = _by_name(member_tools, "send_message")
    assert isinstance(member_send, ReportToLeaderTool)
    to_schema = member_send.card.input_params["properties"]["to"]
    assert "anyOf" not in to_schema
    # The enum is role words, not the concrete leader member_name.
    assert to_schema["enum"] == ["leader", "user"]
    assert LEADER_NAME not in to_schema["enum"]

    # content/summary descriptions are reused verbatim from send_message.*
    assert (
        member_send.card.input_params["properties"]["content"]["description"]
        == leader_send.card.input_params["properties"]["content"]["description"]
    )


@pytest.mark.asyncio
@pytest.mark.level0
async def test_report_to_leader_resolves_leader_from_db(db):
    """A member never handed a leader name resolves it from the team_info row."""
    backend = TeamBackend(
        team_name=TEAM_NAME,
        member_name=DEV_1,
        is_leader=False,
        db=db,
        messager=AsyncMock(spec=Messager),
    )
    assert backend.leader_member_name == ""  # not seeded at construction
    assert await backend.resolve_leader_member_name() == LEADER_NAME  # read from DB

    tools = create_team_tools(role="teammate", agent_team=backend, dispatch_mode="scheduled")
    send = _by_name(tools, "send_message")
    result = await send.invoke({"to": "leader", "content": "done"})
    assert result.success
    assert result.data["to"] == LEADER_NAME


@pytest.mark.asyncio
@pytest.mark.level0
async def test_report_to_leader_soft_fails_when_leader_unresolvable(db):
    """No leader on record (no team row) -> to="leader" fails at delivery, not construction."""
    backend = TeamBackend(
        team_name="ghost_team_with_no_row",
        member_name=DEV_1,
        is_leader=False,
        db=db,
        messager=AsyncMock(spec=Messager),
    )
    # The role-word enum still assembles — resolution is deferred to delivery.
    tools = create_team_tools(role="teammate", agent_team=backend, dispatch_mode="scheduled")
    send = _by_name(tools, "send_message")
    assert send.card.input_params["properties"]["to"]["enum"] == ["leader", "user"]

    result = await send.invoke({"to": "leader", "content": "done"})
    assert not result.success
    assert "leader" in result.error


# ---------------------------------------------------------------------------
# Runtime behaviour
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.level0
async def test_report_to_leader_rejects_peers_at_invoke(db):
    """MCP clients call invoke() without schema validation — invoke enforces too."""
    tools = create_team_tools(
        role="teammate", agent_team=_backend(db, DEV_1, False), dispatch_mode="scheduled"
    )
    send = _by_name(tools, "send_message")

    peer = await send.invoke({"to": DEV_2, "content": "psst"})
    assert not peer.success
    assert "must be one of" in peer.error

    # The concrete leader member_name is not a valid recipient — only the role
    # word is. This keeps the schema and the enforcement in lockstep.
    by_name = await send.invoke({"to": LEADER_NAME, "content": "done"})
    assert not by_name.success

    broadcast = await send.invoke({"to": "*", "content": "hi all"})
    assert not broadcast.success

    multicast = await send.invoke({"to": [DEV_2], "content": "hi"})
    assert not multicast.success
    assert "must be a string" in multicast.error

    # The role word resolves to the real leader and delivers.
    to_leader = await send.invoke({"to": "leader", "content": "done"})
    assert to_leader.success
    assert to_leader.data["to"] == LEADER_NAME

    to_user = await send.invoke({"to": "user", "content": "answering you"})
    assert to_user.success


@pytest.mark.asyncio
@pytest.mark.level0
async def test_scheduled_create_task_rejects_unknown_or_missing_assignee(db):
    """Assignee validation happens at the tool boundary, before the transaction."""
    tools = create_team_tools(
        role="leader", agent_team=_backend(db, LEADER_NAME, True, dispatch_mode="scheduled"), dispatch_mode="scheduled"
    )
    create_task = _by_name(tools, "create_task")

    missing = await create_task.invoke({"tasks": [{"title": "t", "content": "c"}]})
    assert not missing.success
    assert "assignee_display_name" in missing.error

    unknown = await create_task.invoke({"tasks": [{"title": "t", "content": "c", "assignee_display_name": "ghost"}]})
    assert not unknown.success
    assert "not found" in unknown.error

    leader = await create_task.invoke({"tasks": [{"title": "t", "content": "c", "assignee_display_name": LEADER_NAME}]})
    assert not leader.success
    assert "team leader" in leader.error


@pytest.mark.asyncio
@pytest.mark.level0
async def test_scheduled_create_task_lands_assignee_atomically(db):
    """One atomic add_graph: assignee rides along; assignment != execution.

    Both tasks land with their owner on record but neither starts here —
    assignment and execution-start are separate events in scheduled dispatch.
    The unblocked task rests at PENDING(assignee) awaiting the scheduler; the
    dependent one is BLOCKED(assignee).
    """
    backend = _backend(db, LEADER_NAME, True, dispatch_mode="scheduled")
    tools = create_team_tools(role="leader", agent_team=backend, dispatch_mode="scheduled")
    create_task = _by_name(tools, "create_task")

    result = await create_task.invoke(
        {
            "tasks": [
                {"task_id": "t1", "title": "first", "content": "c", "assignee_display_name": DEV_1},
                {"task_id": "t2", "title": "second", "content": "c", "assignee_display_name": DEV_2, "depends_on": ["t1"]},
            ]
        }
    )
    assert result.success, result.error

    t1 = await backend.task_manager.get("t1")
    t2 = await backend.task_manager.get("t2")
    # No dependencies -> assigned but not started; the scheduler starts it later.
    assert t1.status == TaskStatus.PENDING.value
    assert t1.assignee == DEV_1
    # Blocked, and the owner is already on record — no follow-up assign needed.
    assert t2.status == TaskStatus.BLOCKED.value
    assert t2.assignee == DEV_2

    text = create_task.map_result(result)
    assert DEV_1 in text and DEV_2 in text
    assert "blocked" in text


@pytest.mark.asyncio
@pytest.mark.level0
async def test_scheduled_task_starts_and_completes(db):
    """The scheduled path: PENDING(assignee) -> IN_PROGRESS -> COMPLETED.

    ``start_task`` (called by the scheduler) is the only thing that moves a
    task off PENDING in scheduled dispatch; a member never claims.
    """
    backend = _backend(db, LEADER_NAME, True, dispatch_mode="scheduled")
    tm = backend.task_manager
    tools = create_team_tools(role="leader", agent_team=backend, dispatch_mode="scheduled")
    create_task = _by_name(tools, "create_task")

    result = await create_task.invoke(
        {"tasks": [{"task_id": "s1", "title": "solo", "content": "c", "assignee_display_name": DEV_1}]}
    )
    assert result.success, result.error
    assert (await tm.get("s1")).status == TaskStatus.PENDING.value

    # The scheduler starts it -> IN_PROGRESS, owner unchanged.
    assert (await tm.start_task("s1")).ok
    started = await tm.get("s1")
    assert started.status == TaskStatus.IN_PROGRESS.value
    assert started.assignee == DEV_1

    # Idempotent re-start is a no-op success.
    assert (await tm.start_task("s1")).ok

    # A build-mode member completes straight from IN_PROGRESS.
    tm_dev = TeamTaskManager(team_name=TEAM_NAME, member_name=DEV_1, db=db, messager=AsyncMock(spec=Messager))
    assert (await tm_dev.complete("s1")).ok
    assert (await tm.get("s1")).status == TaskStatus.COMPLETED.value


@pytest.mark.asyncio
@pytest.mark.level0
async def test_scheduled_start_enforces_one_active_task(db):
    """A member may hold at most one active (PLANNING/IN_PROGRESS/IN_REVIEW) task at a time."""
    backend = _backend(db, LEADER_NAME, True, dispatch_mode="scheduled")
    tm = backend.task_manager
    tools = create_team_tools(role="leader", agent_team=backend, dispatch_mode="scheduled")
    create_task = _by_name(tools, "create_task")

    await create_task.invoke(
        {
            "tasks": [
                {"task_id": "a", "title": "a", "content": "c", "assignee_display_name": DEV_1},
                {"task_id": "b", "title": "b", "content": "c", "assignee_display_name": DEV_1},
            ]
        }
    )
    assert (await tm.start_task("a")).ok
    # Starting a second task for the same member is rejected while "a" runs.
    second = await tm.start_task("b")
    assert not second.ok
    assert "active task" in second.reason
    assert (await tm.get("b")).status == TaskStatus.PENDING.value


@pytest.mark.asyncio
@pytest.mark.level0
async def test_start_task_rejects_unassigned(db):
    """An unassigned (autonomous) pending task cannot be started."""
    backend = _backend(db, LEADER_NAME, True)
    tm = backend.task_manager
    tools = create_team_tools(role="leader", agent_team=backend)
    create_task = _by_name(tools, "create_task")

    await create_task.invoke({"tasks": [{"task_id": "u1", "title": "x", "content": "c"}]})
    result = await tm.start_task("u1")
    assert not result.ok
    assert "no assignee" in result.reason


@pytest.mark.asyncio
@pytest.mark.level0
async def test_autonomous_create_task_leaves_tasks_unassigned(db):
    """The autonomous variant still leaves tasks unassigned when no owner is provided."""
    backend = _backend(db, LEADER_NAME, True)
    tools = create_team_tools(role="leader", agent_team=backend)
    create_task = _by_name(tools, "create_task")

    result = await create_task.invoke({"tasks": [{"task_id": "a1", "title": "x", "content": "c"}]})
    assert result.success, result.error

    task = await backend.task_manager.get("a1")
    assert task.status == TaskStatus.PENDING.value
    assert task.assignee is None


@pytest.mark.asyncio
@pytest.mark.level0
async def test_autonomous_create_task_can_preassign_existing_non_leader(db):
    """Autonomous pre-assignment reserves a pending task for that member."""
    backend = _backend(db, LEADER_NAME, True)
    tools = create_team_tools(role="leader", agent_team=backend)
    create_task = _by_name(tools, "create_task")

    result = await create_task.invoke(
        {"tasks": [{"task_id": "a2", "title": "assigned", "content": "c", "assignee_display_name": DEV_1}]}
    )
    assert result.success, result.error

    task = await backend.task_manager.get("a2")
    assert task.status == TaskStatus.PENDING.value
    assert task.assignee == DEV_1
    assert create_task.map_result(result).endswith(f"-> {DEV_1}")


@pytest.mark.asyncio
@pytest.mark.level0
async def test_autonomous_create_task_rejects_leader_or_unknown_assignee(db):
    """Autonomous assignee is optional, but any provided owner must be valid."""
    tools = create_team_tools(role="leader", agent_team=_backend(db, LEADER_NAME, True))
    create_task = _by_name(tools, "create_task")

    leader = await create_task.invoke({"tasks": [{"title": "t", "content": "c", "assignee_display_name": LEADER_NAME}]})
    assert not leader.success
    assert "team leader" in leader.error

    unknown = await create_task.invoke({"tasks": [{"title": "t", "content": "c", "assignee_display_name": "ghost"}]})
    assert not unknown.success
    assert "not found" in unknown.error


@pytest.mark.asyncio
@pytest.mark.level0
async def test_autonomous_member_claims_task_preassigned_to_self(db):
    """A pending task assigned at create time can be started by the owner."""
    leader_backend = _backend(db, LEADER_NAME, True)
    create_task = _by_name(create_team_tools(role="leader", agent_team=leader_backend), "create_task")
    result = await create_task.invoke(
        {"tasks": [{"task_id": "a3", "title": "assigned", "content": "c", "assignee_display_name": DEV_1}]}
    )
    assert result.success, result.error

    member_manager = TeamTaskManager(team_name=TEAM_NAME, member_name=DEV_1, db=db, messager=AsyncMock(spec=Messager))
    claim = await member_manager.claim("a3")
    assert claim.ok, claim.reason

    task = await leader_backend.task_manager.get("a3")
    assert task.status == TaskStatus.IN_PROGRESS.value
    assert task.assignee == DEV_1


@pytest.mark.asyncio
@pytest.mark.level0
async def test_update_task_completed_returns_guidance(db):
    """Leader cannot complete a task directly; the tool explains the correct path."""
    backend = _backend(db, LEADER_NAME, True)
    create_task = _by_name(create_team_tools(role="leader", agent_team=backend), "create_task")
    create = await create_task.invoke({"tasks": [{"task_id": "a4", "title": "x", "content": "c"}]})
    assert create.success, create.error
    update_task = _by_name(create_team_tools(role="leader", agent_team=backend), "update_task")

    result = await update_task.invoke({"task_id": "a4", "status": "completed"})
    assert not result.success
    assert "cannot mark a task completed" in result.error
    assert "non-leader member" in result.error


@pytest.mark.asyncio
@pytest.mark.level0
async def test_update_task_rejects_unknown_status(db):
    """Bypassed schema validation still receives a clear invalid-status error."""
    backend = _backend(db, LEADER_NAME, True)
    create_task = _by_name(create_team_tools(role="leader", agent_team=backend), "create_task")
    create = await create_task.invoke({"tasks": [{"task_id": "a5", "title": "x", "content": "c"}]})
    assert create.success, create.error
    update_task = _by_name(create_team_tools(role="leader", agent_team=backend), "update_task")

    result = await update_task.invoke({"task_id": "a5", "status": "blocked"})
    assert not result.success
    assert "Invalid status" in result.error
    assert "omit status" in result.error
    assert "status='cancelled'" in result.error


# ---------------------------------------------------------------------------
# The one test that catches a missing en fragment / locale key
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.level0
@pytest.mark.parametrize("lang", ["cn", "en"])
@pytest.mark.parametrize("dispatch_mode", ["autonomous", "scheduled"])
@pytest.mark.parametrize("role", ["leader", "teammate", "human_agent"])
async def test_every_toolset_assembles(db, lang, dispatch_mode, role):
    """Cartesian smoke test.

    Covers, in one sweep: a missing ``_desc`` file, a missing shared fragment,
    a missing STRINGS parameter key, and a missing entry in a variant table —
    every one of them raises during ``create_team_tools``.
    """
    is_leader = role == "leader"
    member = LEADER_NAME if is_leader else DEV_1
    tools = create_team_tools(
        role=role,
        agent_team=_backend(db, member, is_leader),
        dispatch_mode=dispatch_mode,
        lang=lang,
    )
    assert tools
    for tool in tools:
        assert tool.card.description
        assert "{{" not in tool.card.description


@pytest.mark.asyncio
@pytest.mark.level0
@pytest.mark.parametrize("dispatch_mode", ["autonomous", "scheduled"])
@pytest.mark.parametrize("role", ["leader", "teammate", "human_agent"])
async def test_every_tool_declares_an_object_schema(db, dispatch_mode, role):
    """Every tool's ``input_params`` is a JSON Schema object.

    ``ToolCard.input_params`` defaults to ``{}``, which has no ``type`` — a
    strict OpenAI-compatible endpoint rejects the *entire* request over one
    such tool ("schema must be a JSON Schema of 'type: object', got 'type:
    null'"), so a single argument-less tool that forgets its schema takes the
    whole toolset down. A tool that takes no arguments still declares
    ``{"type": "object", "properties": {}}``.
    """
    is_leader = role == "leader"
    member = LEADER_NAME if is_leader else DEV_1
    tools = create_team_tools(
        role=role,
        agent_team=_backend(db, member, is_leader),
        dispatch_mode=dispatch_mode,
        swarmflow_model_resolver=lambda name: None,
    )
    typeless = [
        tool.card.name
        for tool in tools
        if not (isinstance(tool.card.input_params, dict) and tool.card.input_params.get("type") == "object")
    ]
    assert not typeless, f"tools with no object schema (strict endpoints 400 on these): {typeless}"


# ---------------------------------------------------------------------------
# Verify gate (F_59): reviewer column + verify_task tool
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.level0
@pytest.mark.parametrize(
    "role,dispatch_mode,has_verify",
    [
        ("teammate", "autonomous", True),
        ("teammate", "scheduled", True),
        ("human_agent", "autonomous", True),
        ("leader", "autonomous", False),
    ],
)
async def test_verify_task_registered_for_members_not_leader(db, role, dispatch_mode, has_verify):
    """verify_task is a member/reviewer capability; the leader assigns reviewers, not verifies."""
    is_leader = role == "leader"
    member = LEADER_NAME if is_leader else DEV_1
    tools = create_team_tools(
        role=role,
        agent_team=_backend(db, member, is_leader),
        dispatch_mode=dispatch_mode,
    )
    assert ("verify_task" in _tool_names(tools)) is has_verify


@pytest.mark.asyncio
@pytest.mark.level0
async def test_create_task_carries_reviewer(db):
    """A scheduled leader-created task persists its reviewer list."""
    backend = _backend(db, LEADER_NAME, True, dispatch_mode="scheduled")
    tools = create_team_tools(role="leader", agent_team=backend, dispatch_mode="scheduled")
    create_task = _by_name(tools, "create_task")

    result = await create_task.invoke(
        {"tasks": [{"task_id": "r1", "title": "t", "content": "c", "assignee_display_name": DEV_1, "reviewer": [DEV_2]}]}
    )
    assert result.success, result.error
    task = await backend.task_manager.get("r1")
    assert task.reviewers() == [DEV_2]


@pytest.mark.asyncio
@pytest.mark.level0
async def test_create_task_rejects_reviewer_equal_assignee(db):
    """A reviewer may not be the task's own author."""
    backend = _backend(db, LEADER_NAME, True, dispatch_mode="scheduled")
    tools = create_team_tools(role="leader", agent_team=backend, dispatch_mode="scheduled")
    create_task = _by_name(tools, "create_task")

    result = await create_task.invoke(
        {"tasks": [{"task_id": "r1", "title": "t", "content": "c", "assignee_display_name": DEV_1, "reviewer": [DEV_1]}]}
    )
    assert not result.success
    assert "their own task" in result.error


@pytest.mark.asyncio
@pytest.mark.level0
async def test_create_task_allows_role_based_reviewer(db):
    """Reviewer names in scheduled dispatch may be role labels — the scheduler handles them."""
    backend = _backend(db, LEADER_NAME, True, dispatch_mode="scheduled")
    tools = create_team_tools(role="leader", agent_team=backend, dispatch_mode="scheduled")
    create_task = _by_name(tools, "create_task")

    result = await create_task.invoke(
        {"tasks": [{"task_id": "r1", "title": "t", "content": "c", "assignee_display_name": DEV_1, "reviewer": ["ghost"]}]}
    )
    assert result.success


@pytest.mark.asyncio
@pytest.mark.level0
async def test_verify_task_tool_pass_flow(db):
    """VerifyTaskTool wires a reviewer's pass verdict through to COMPLETED."""
    # Leader assigns an author + reviewer, author completes -> IN_REVIEW.
    leader_tm = TeamTaskManager(team_name=TEAM_NAME, member_name=LEADER_NAME, db=db, messager=AsyncMock(spec=Messager))
    from openjiuwen.agent_teams.schema.task import TaskGraphSpec

    await leader_tm.add_graph(
        [TaskGraphSpec(title="w", content="c", task_id="v1", assignee=DEV_1, reviewer=(DEV_2,))]
    )
    await leader_tm.start_task("v1")
    author_tm = TeamTaskManager(team_name=TEAM_NAME, member_name=DEV_1, db=db, messager=AsyncMock(spec=Messager))
    await author_tm.complete("v1")
    assert (await db.task.get_task("v1")).status == TaskStatus.IN_REVIEW.value

    # Reviewer DEV_2 verifies via the tool.
    reviewer_tools = create_team_tools(role="teammate", agent_team=_backend(db, DEV_2, False))
    verify = _by_name(reviewer_tools, "verify_task")
    result = await verify.invoke({"task_id": "v1", "decision": "pass"})
    assert result.success, result.error
    assert (await db.task.get_task("v1")).status == TaskStatus.COMPLETED.value


@pytest.mark.asyncio
@pytest.mark.level0
async def test_view_task_in_review_lists_reviewers_tasks(db):
    """view_task(action=in_review) surfaces the tasks a member must verify."""
    leader_tm = TeamTaskManager(team_name=TEAM_NAME, member_name=LEADER_NAME, db=db, messager=AsyncMock(spec=Messager))
    from openjiuwen.agent_teams.schema.task import TaskGraphSpec

    await leader_tm.add_graph(
        [TaskGraphSpec(title="w", content="c", task_id="v1", assignee=DEV_1, reviewer=(DEV_2,))]
    )
    await leader_tm.start_task("v1")
    author_tm = TeamTaskManager(team_name=TEAM_NAME, member_name=DEV_1, db=db, messager=AsyncMock(spec=Messager))
    await author_tm.complete("v1")

    reviewer_tools = create_team_tools(role="teammate", agent_team=_backend(db, DEV_2, False))
    view = _by_name(reviewer_tools, "view_task")
    assert "in_review" in view.card.input_params["properties"]["action"]["enum"]
    result = await view.invoke({"action": "in_review"})
    assert result.success
    assert [task["task_id"] for task in result.data["tasks"]] == ["v1"]


# ---------------------------------------------------------------------------
# assignee_display_name resolution (opaque member_name must not be accepted)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.level0
async def test_create_task_resolves_display_name_not_member_name(db):
    """Display names map to opaque member_names; raw agent keys are rejected."""
    await db.member.create_member(
        member_name="mtgioim320ez0x",
        team_name=TEAM_NAME,
        display_name="欧冶",
        agent_card=AgentCard().model_dump_json(),
        status="READY",
        mode=MemberMode.BUILD_MODE.value,
    )
    await db.member.create_member(
        member_name="mtgipco4ngwxyf",
        team_name=TEAM_NAME,
        display_name="张衡",
        agent_card=AgentCard().model_dump_json(),
        status="READY",
        mode=MemberMode.BUILD_MODE.value,
    )
    await db.member.create_member(
        member_name="mtgio52rlsgiyy",
        team_name=TEAM_NAME,
        display_name="墨翟",
        agent_card=AgentCard().model_dump_json(),
        status="READY",
        mode=MemberMode.BUILD_MODE.value,
    )

    backend = _backend(db, LEADER_NAME, True)
    create_task = _by_name(create_team_tools(role="leader", agent_team=backend), "create_task")

    ok = await create_task.invoke(
        {
            "tasks": [
                {
                    "task_id": "t-zhangheng",
                    "title": "draft",
                    "content": "c",
                    "assignee_display_name": "张衡",
                }
            ]
        }
    )
    assert ok.success, ok.error
    assert (await backend.task_manager.get("t-zhangheng")).assignee == "mtgipco4ngwxyf"
    assert ok.data.get("assignee_display_name") == "张衡"
    assert "张衡" in create_task.map_result(ok)

    # Opaque member_name / agent_key must not be accepted as assignee.
    legacy = await create_task.invoke(
        {
            "tasks": [
                {
                    "task_id": "t-legacy",
                    "title": "bad",
                    "content": "c",
                    "assignee": "mtgipco4ngwxyf",
                }
            ]
        }
    )
    assert not legacy.success
    assert "assignee_display_name" in legacy.error

    # Passing the opaque key as display name also fails (exact display match only).
    by_key = await create_task.invoke(
        {
            "tasks": [
                {
                    "task_id": "t-key",
                    "title": "bad",
                    "content": "c",
                    "assignee_display_name": "mtgipco4ngwxyf",
                }
            ]
        }
    )
    assert not by_key.success
    assert "not found" in by_key.error

    # Batch: one bad name rejects the whole call; no partial writes.
    batch = await create_task.invoke(
        {
            "tasks": [
                {
                    "task_id": "t-ok",
                    "title": "ok",
                    "content": "c",
                    "assignee_display_name": "欧冶",
                },
                {
                    "task_id": "t-bad",
                    "title": "bad",
                    "content": "c",
                    "assignee_display_name": "mtgio52rlsgiyy",
                },
            ]
        }
    )
    assert not batch.success
    assert await backend.task_manager.get("t-ok") is None
    assert await backend.task_manager.get("t-bad") is None


@pytest.mark.asyncio
@pytest.mark.level0
async def test_update_task_resolves_assignee_display_name(db):
    """update_task assigns via display_name and rejects legacy assignee."""
    await db.member.create_member(
        member_name="mtgipco4ngwxyf",
        team_name=TEAM_NAME,
        display_name="张衡",
        agent_card=AgentCard().model_dump_json(),
        status="READY",
        mode=MemberMode.BUILD_MODE.value,
    )
    backend = _backend(db, LEADER_NAME, True)
    tools = create_team_tools(role="leader", agent_team=backend)
    create_task = _by_name(tools, "create_task")
    update_task = _by_name(tools, "update_task")

    created = await create_task.invoke({"tasks": [{"task_id": "u1", "title": "x", "content": "c"}]})
    assert created.success, created.error

    legacy = await update_task.invoke({"task_id": "u1", "assignee": "mtgipco4ngwxyf"})
    assert not legacy.success
    assert "assignee_display_name" in legacy.error

    result = await update_task.invoke({"task_id": "u1", "assignee_display_name": "张衡"})
    assert result.success, result.error
    assert (await backend.task_manager.get("u1")).assignee == "mtgipco4ngwxyf"


@pytest.mark.asyncio
@pytest.mark.level0
async def test_create_task_ignores_empty_legacy_assignee(db):
    """null/empty legacy assignee is treated as omitted, not a hard reject."""
    backend = _backend(db, LEADER_NAME, True)
    create_task = _by_name(create_team_tools(role="leader", agent_team=backend), "create_task")

    for legacy in (None, "", "  "):
        result = await create_task.invoke(
            {
                "tasks": [
                    {
                        "task_id": f"empty-{legacy!r}",
                        "title": "x",
                        "content": "c",
                        "assignee": legacy,
                    }
                ]
            }
        )
        assert result.success, result.error
        assert (await backend.task_manager.get(f"empty-{legacy!r}")).assignee is None


@pytest.mark.asyncio
@pytest.mark.level0
async def test_update_task_cancel_all_ignores_assignee_display_name(db):
    """cancel_all must not fail because an unrelated assignee_display_name is present."""
    backend = _backend(db, LEADER_NAME, True)
    tools = create_team_tools(role="leader", agent_team=backend)
    create_task = _by_name(tools, "create_task")
    update_task = _by_name(tools, "update_task")

    created = await create_task.invoke({"tasks": [{"task_id": "c1", "title": "x", "content": "c"}]})
    assert created.success, created.error

    result = await update_task.invoke(
        {
            "task_id": "*",
            "status": "cancelled",
            "assignee_display_name": "ghost-not-on-roster",
        }
    )
    assert result.success, result.error
    assert result.data["cancelled_count"] == 1


@pytest.mark.asyncio
@pytest.mark.level0
async def test_send_message_p2p_mentioning_third_party_returns_hint(db):
    """A P2P body @-mentioning a teammate warns the sender it is not a delivery."""
    tools = create_team_tools(role="leader", agent_team=_backend(db, LEADER_NAME, True))
    send = _by_name(tools, "send_message")

    result = await send.invoke({"to": DEV_1, "content": "请 @dev-2 接棒继续讨论"})

    assert result.success
    hint = result.data["hint"]
    assert DEV_2 in hint
    assert DEV_1 in hint
    assert "send_message" in hint

    # map_result appends the hint below the success line.
    text = send.map_result(result)
    assert hint in text
    assert text.startswith("Message Already sent from")


@pytest.mark.asyncio
@pytest.mark.level0
async def test_send_message_mentioning_only_recipient_has_no_hint(db):
    """@-mentioning the recipient itself is a real delivery — no warning."""
    tools = create_team_tools(role="leader", agent_team=_backend(db, LEADER_NAME, True))
    send = _by_name(tools, "send_message")

    result = await send.invoke({"to": DEV_1, "content": "@dev-1 请继续"})

    assert result.success
    assert "hint" not in result.data
    assert "\n" not in send.map_result(result)
