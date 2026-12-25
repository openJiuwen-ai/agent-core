# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Debate rounds are declaration-bounded on both ends (F_73 revision).

Field incidents (2026-12-04/07, three sessions): a leader wrap-up broadcast
sent after all tasks reached their terminal state was silently enrolled as a
debate invitation, because enrollment inferred the debate branch from the
board state alone. Every member that had (correctly) stayed quiet after the
broadcast then received a "[系统提醒] 本轮讨论已邀请你参与" nudge, burned a
model round replying final_report, and the leader was woken once more to
synthesize a phantom wrap-up.

The fix makes the round lifecycle explicit on both ends, symmetric with the
member-side ``final_report`` flag that already closes a round:

* Enrollment is opt-in: only ``send_message`` calls carrying
  ``debate_invite=true`` begin a round. The no-open-tasks check is retained
  as a negative guard, never a trigger.
* Branch-exclusivity self-heal: the debate branch forbids ``create_task``,
  so the leader's rail abandons any active round the moment a create_task
  tool call passes through it — covering both the same-response race
  (``after_model_call`` runs before tools execute) and the re-arm at task
  wrap-up.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from openjiuwen.agent_teams.messager import Messager
from openjiuwen.agent_teams.rails.debate_round_cap_rail import DebateRoundCapRail
from openjiuwen.agent_teams.context import reset_session_id, set_session_id
from openjiuwen.agent_teams.schema.status import MemberMode, MemberStatus
from openjiuwen.agent_teams.schema.team import TeamRole
from openjiuwen.agent_teams.tools.database import (
    DatabaseConfig,
    DatabaseType,
    TeamDatabase,
)
from openjiuwen.agent_teams.tools.team import TeamBackend
from openjiuwen.core.foundation.llm import AssistantMessage, ToolCall
from openjiuwen.core.single_agent.rail.base import ModelCallInputs, ToolCallInputs
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.harness.tools.base_tool import ToolOutput


@pytest.fixture
def db_config():
    return DatabaseConfig(db_type=DatabaseType.SQLITE, connection_string=":memory:")


@pytest_asyncio.fixture
async def db(db_config):
    token = set_session_id("session_id")
    database = TeamDatabase(db_config)
    try:
        await database.initialize()
        yield database
    finally:
        reset_session_id(token)
        await database.close()


@pytest_asyncio.fixture
async def message_bus():
    bus = AsyncMock(spec=Messager)
    yield bus


@pytest_asyncio.fixture
async def agent_team(db, message_bus):
    await db.team.create_team(
        team_name="test_team",
        display_name="Test Team",
        leader_member_name="leader1",
    )
    return TeamBackend(
        team_name="test_team",
        member_name="leader1",
        db=db,
        messager=message_bus,
        is_leader=True,
    )


async def _seed_member(db: TeamDatabase, member_name: str, status: str) -> None:
    await db.member.create_member(
        member_name=member_name,
        team_name="test_team",
        display_name=member_name,
        agent_card=AgentCard().model_dump_json(),
        status=status,
        mode=MemberMode.BUILD_MODE.value,
    )


async def _seed_roster(db: TeamDatabase) -> None:
    for name in ("leader1", "member1", "member2", "member3"):
        await _seed_member(db, name, MemberStatus.READY.value)


async def _relay_nudges(agent_team: TeamBackend) -> list:
    msgs = await agent_team.message_manager.get_team_messages("test_team")
    nudges = []
    for m in msgs:
        meta = m.coordination_meta
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except ValueError:
                meta = None
        if isinstance(meta, dict) and meta.get("relay_nudge"):
            nudges.append(m)
    return nudges


def _tool_call(call_id: str, name: str, **arguments) -> ToolCall:
    return ToolCall(
        id=call_id,
        name=name,
        type="function",
        arguments=json.dumps(arguments, ensure_ascii=False),
    )


def _model_ctx(*calls: ToolCall) -> SimpleNamespace:
    return SimpleNamespace(
        inputs=ModelCallInputs(response=AssistantMessage(content="", tool_calls=list(calls))),
        extra={},
    )


def _tool_ctx(call: ToolCall, result: object = None) -> SimpleNamespace:
    return SimpleNamespace(
        inputs=ToolCallInputs(
            tool_call=call,
            tool_name=call.name,
            tool_args=json.loads(call.arguments),
            tool_result=result,
        ),
        extra={},
    )


def _leader_rail(agent_team: TeamBackend) -> DebateRoundCapRail:
    return DebateRoundCapRail(
        max_debate_rounds=5,
        team_backend=agent_team,
        member_name="leader1",
        role=TeamRole.LEADER,
        language="cn",
    )


async def _run_one_task(agent_team: TeamBackend) -> None:
    """Task round: create → claim → complete, so the board is all-terminal."""
    task = await agent_team.task_manager.add(title="T", content="c")
    assert await agent_team.task_manager.claim(task.task_id)
    await agent_team.task_manager.complete(task.task_id)


async def _settle_invite(
    agent_team: TeamBackend,
    rail: DebateRoundCapRail,
    call: ToolCall,
    *,
    tag: bool = True,
) -> None:
    """Deliver the enrolled invite the way the real tool would, then settle.

    before_tool_call injects the invite meta; the tool persists it on the
    message as coordination_meta (tool_message.py normalize_debate_meta);
    after_tool_call settles the invitation batch.
    """
    ctx = _tool_ctx(call)
    await rail.before_tool_call(ctx)
    if tag and "_team_debate_meta" in ctx.inputs.tool_args:
        from openjiuwen.agent_teams.debate import normalize_debate_meta

        invite_meta = normalize_debate_meta(ctx.inputs.tool_args["_team_debate_meta"])
        to = ctx.inputs.tool_args.get("to")
        if isinstance(to, list):
            await agent_team.message_manager.multicast_message(
                content=str(ctx.inputs.tool_args.get("content", "")),
                to_member_names=list(to),
                from_member_name="leader1",
                coordination_meta=invite_meta,
            )
        else:
            await agent_team.message_manager.broadcast_message(
                content=str(ctx.inputs.tool_args.get("content", "")),
                from_member_name="leader1",
                coordination_meta=invite_meta,
            )
    await rail.after_tool_call(_tool_ctx(call, ToolOutput(success=True)))


# ---------------------------------------------------------------------------
# The reported bug: wrap-up traffic must never enroll a debate round
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.level0
async def test_wrapup_broadcast_without_flag_never_enrolls_or_nudges(agent_team, db):
    """Task-wrap-up broadcast (the field trigger) stays business traffic.

    The 12-04 session shape: one task done, member1 already reported, the
    leader broadcasts the closure after the board turned all-terminal. No
    phantom round, no invitee nudge, no phantom wrap-up wakeup.
    """
    await _seed_roster(db)
    await _run_one_task(agent_team)
    await agent_team.message_manager.send_message(
        content="T 完成，结果如下",
        to_member_name="leader1",
        from_member_name="member1",
    )
    rail = _leader_rail(agent_team)

    closure_call = _tool_call(
        "call-close",
        "send_message",
        to="*",
        content="本轮任务已收口：团队转入待命，无新任务不认领。",
    )
    await rail.after_model_call(_model_ctx(closure_call))

    assert rail._debate.round_id is None  # no flag, no enrollment

    await _settle_invite(agent_team, rail, closure_call, tag=False)
    assert agent_team.debate_state.expected_participants == set()

    assert await agent_team.has_pending_relay_turn() is False
    assert await _relay_nudges(agent_team) == []

    wakeup = AsyncMock(return_value=True)
    agent_team.debate_state.bind_leader_wakeup(wakeup)
    for name in ("member1", "member2", "member3"):
        assert await agent_team.debate_state.capture_report(None, name, "无需参与") is False
    assert wakeup.await_count == 0


# ---------------------------------------------------------------------------
# The legitimate path: a flagged kickoff behaves exactly as before
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.level0
async def test_flagged_kickoff_enrolls_and_nudges_silent_invitees(agent_team, db):
    """A declared kickoff on a taskless board keeps the whole F_73 machinery."""
    await _seed_roster(db)
    rail = _leader_rail(agent_team)

    kickoff_call = _tool_call(
        "call-invite",
        "send_message",
        to="*",
        content="请就方案 A/B 发表观点",
        debate_invite=True,
    )
    await rail.after_model_call(_model_ctx(kickoff_call))

    assert rail._debate.round_id is not None

    await _settle_invite(agent_team, rail, kickoff_call)
    assert agent_team.debate_state.expected_participants == {
        "member1",
        "member2",
        "member3",
    }

    # Genuine silent invitees get exactly the designed one-shot nudge.
    assert await agent_team.has_pending_relay_turn() is True
    assert len(await _relay_nudges(agent_team)) == 3

    wakeup = AsyncMock(return_value=True)
    agent_team.debate_state.bind_leader_wakeup(wakeup)
    round_id = agent_team.debate_state.round_id
    for name in ("member1", "member2", "member3"):
        assert await agent_team.debate_state.capture_report(round_id, name, "观点") is True
    assert wakeup.await_count == 1
    assert agent_team.debate_state.finalized is True


# ---------------------------------------------------------------------------
# Branch exclusivity: task creation abandons an active round
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.level0
async def test_create_task_abandons_active_round_and_never_re_arms(agent_team, db):
    """A declared debate that meets task creation dies at creation time.

    Closes both field edge cases: the same-response race (after_model_call
    runs before create_task executes) and the re-arm at task wrap-up — the
    12-04 phantom chain started exactly at a completed board.
    """
    await _seed_roster(db)
    rail = _leader_rail(agent_team)

    kickoff_call = _tool_call(
        "call-invite",
        "send_message",
        to=["member1", "member2"],
        content="请就方案 A/B 发表观点",
        debate_invite=True,
    )
    await rail.after_model_call(_model_ctx(kickoff_call))
    await _settle_invite(agent_team, rail, kickoff_call)
    assert agent_team.debate_state.round_id is not None

    create_call = _tool_call("call-task", "create_task", tasks=[{"title": "T", "content": "c"}])
    await rail.before_tool_call(_tool_ctx(create_call))

    assert agent_team.debate_state.round_id is None  # abandoned, not suspended

    task = await agent_team.task_manager.add(title="T", content="c")
    assert await agent_team.task_manager.claim(task.task_id)
    await agent_team.task_manager.complete(task.task_id)

    assert await agent_team.has_pending_relay_turn() is False
    assert await _relay_nudges(agent_team) == []


@pytest.mark.asyncio
@pytest.mark.level0
async def test_same_response_create_task_and_flagged_invite_is_abandoned(agent_team, db):
    """The race itself: enrollment happens pre-execution, the heal runs at the tool."""
    await _seed_roster(db)
    rail = _leader_rail(agent_team)

    create_call = _tool_call("call-task", "create_task", tasks=[{"title": "T", "content": "c"}])
    kickoff_call = _tool_call(
        "call-invite",
        "send_message",
        to="*",
        content="请就方案 A/B 发表观点",
        debate_invite=True,
    )
    await rail.after_model_call(_model_ctx(create_call, kickoff_call))
    # after_model_call runs before tools: the board was still empty.
    assert agent_team.debate_state.round_id is not None

    await rail.before_tool_call(_tool_ctx(create_call))
    assert agent_team.debate_state.round_id is None

    await rail.after_tool_call(_tool_ctx(kickoff_call, ToolOutput(success=True)))
    assert agent_team.debate_state.expected_participants == set()
    assert await agent_team.has_pending_relay_turn() is False
    assert await _relay_nudges(agent_team) == []
