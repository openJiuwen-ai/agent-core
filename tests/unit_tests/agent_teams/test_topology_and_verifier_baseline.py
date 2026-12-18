# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""C1: topology routing + standing verifier USER_REQUEST baseline."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio

from openjiuwen.agent_teams.context import reset_session_id, set_session_id
from openjiuwen.agent_teams.prompts.messages import build_user_request_baseline_text
from openjiuwen.agent_teams.prompts.verifier_recipe import (
    CONTRACT_VERIFIER_MEMBER_NAME,
    build_verifier_spawn_recipe,
    is_contract_verifier,
)
from openjiuwen.agent_teams.schema.team import TeamRole
from openjiuwen.agent_teams.schema.topology import (
    DEFAULT_TOPOLOGY,
    normalize_topology,
    topology_llm_cap,
    topology_needs_verifier,
)
from openjiuwen.agent_teams.team_context import TeamContextTracker
from openjiuwen.agent_teams.tools.database import DatabaseConfig, DatabaseType, TeamDatabase
from openjiuwen.agent_teams.tools.locales import make_translator
from openjiuwen.agent_teams.messager import Messager
from openjiuwen.agent_teams.tools.team import TeamBackend
from openjiuwen.agent_teams.tools.tool_team import BuildTeamTool
from openjiuwen.agent_teams.user_request import write_user_request
from openjiuwen.core.single_agent.schema.agent_card import AgentCard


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
    yield AsyncMock(spec=Messager)


@pytest_asyncio.fixture
async def backend(db, message_bus):
    return TeamBackend(
        team_name="test_team",
        member_name="leader1",
        is_leader=True,
        db=db,
        messager=message_bus,
    )


@pytest.fixture
def sample_agent_card():
    return AgentCard(id="card", name="TestAgent", description="A test agent")


@pytest.mark.parametrize(
    "raw, expected",
    [
        (None, "reviewed"),
        ("", "reviewed"),
        ("  SOLO ", "solo"),
        ("reviewed", "reviewed"),
        ("multi", "multi"),
    ],
)
def test_normalize_topology(raw, expected):
    assert normalize_topology(raw) == expected


def test_normalize_topology_rejects_illegal():
    with pytest.raises(ValueError):
        normalize_topology("1plus1")


def test_topology_caps_and_verifier_flag():
    assert topology_llm_cap("solo") == 1
    assert topology_llm_cap("reviewed") == 2
    assert topology_llm_cap("multi") is None
    assert topology_needs_verifier("solo") is False
    assert topology_needs_verifier("reviewed") is True
    assert DEFAULT_TOPOLOGY == "reviewed"


def test_verifier_recipe_fields():
    recipe = build_verifier_spawn_recipe(language="cn")
    assert recipe["member_name"] == CONTRACT_VERIFIER_MEMBER_NAME
    assert is_contract_verifier(recipe["member_name"])
    assert "USER_REQUEST" in recipe["prompt"]
    assert "verify_task" in recipe["prompt"]
    assert not is_contract_verifier("worker-1")


@pytest.mark.asyncio
async def test_build_team_topology_and_recipe(backend, db):
    tool = BuildTeamTool(backend, make_translator("cn"), language="cn")
    result = await tool.invoke(
        {
            "display_name": "Topo Team",
            "team_desc": "delivery",
            "leader_display_name": "Lead",
            "leader_desc": "PM",
            "topology": "reviewed",
        }
    )
    assert result.success is True
    assert result.data["topology"] == "reviewed"
    assert "verifier_spawn_recipe" in result.data
    assert result.data["verifier_spawn_recipe"]["member_name"] == CONTRACT_VERIFIER_MEMBER_NAME
    team = await db.team.get_team("test_team")
    assert team.topology == "reviewed"
    assert backend.topology() == "reviewed"


@pytest.mark.asyncio
async def test_build_team_omit_topology_defaults_reviewed(backend, db):
    tool = BuildTeamTool(backend, make_translator("cn"))
    result = await tool.invoke(
        {
            "display_name": "Default Topo",
            "team_desc": "delivery",
            "leader_display_name": "Lead",
            "leader_desc": "PM",
        }
    )
    assert result.success is True
    assert result.data["topology"] == "reviewed"
    team = await db.team.get_team("test_team")
    assert team.topology == "reviewed"


@pytest.mark.asyncio
async def test_build_team_rejects_bad_topology(backend):
    tool = BuildTeamTool(backend, make_translator("cn"))
    result = await tool.invoke(
        {
            "display_name": "Bad",
            "team_desc": "x",
            "leader_display_name": "Lead",
            "leader_desc": "PM",
            "topology": "committee",
        }
    )
    assert result.success is False
    assert "Invalid topology" in (result.error or "")


@pytest.mark.asyncio
async def test_solo_spawn_cap(backend, sample_agent_card):
    tool = BuildTeamTool(backend, make_translator("cn"))
    await tool.invoke(
        {
            "display_name": "Solo",
            "team_desc": "mech",
            "leader_display_name": "Lead",
            "leader_desc": "PM",
            "topology": "solo",
        }
    )
    first = await backend.spawn_member(
        member_name="worker-1",
        display_name="Worker",
        agent_card=sample_agent_card,
    )
    assert first.ok is True
    second = await backend.spawn_member(
        member_name="worker-2",
        display_name="Extra",
        agent_card=sample_agent_card,
    )
    assert second.ok is False
    assert "topology=solo" in (second.reason or "")


@pytest.mark.asyncio
async def test_reviewed_spawn_cap(backend, sample_agent_card):
    tool = BuildTeamTool(backend, make_translator("cn"))
    await tool.invoke(
        {
            "display_name": "Reviewed",
            "team_desc": "gate",
            "leader_display_name": "Lead",
            "leader_desc": "PM",
            "topology": "reviewed",
        }
    )
    assert (
        await backend.spawn_member(
            member_name=CONTRACT_VERIFIER_MEMBER_NAME,
            display_name="Verifier",
            agent_card=sample_agent_card,
        )
    ).ok
    assert (
        await backend.spawn_member(
            member_name="worker-1",
            display_name="Worker",
            agent_card=sample_agent_card,
        )
    ).ok
    third = await backend.spawn_member(
        member_name="worker-2",
        display_name="Extra",
        agent_card=sample_agent_card,
    )
    assert third.ok is False
    assert "topology=reviewed" in (third.reason or "")


def test_user_request_baseline_text(tmp_path: Path):
    write_user_request(tmp_path, "请输出面积平方米。")
    text = build_user_request_baseline_text(workspace_path=str(tmp_path), language="cn")
    assert text is not None
    assert "USER_REQUEST.md" in text
    assert "请输出面积平方米。" in text
    assert build_user_request_baseline_text(workspace_path=str(tmp_path / "missing"), language="cn") is None


@pytest.mark.asyncio
async def test_tracker_injects_user_request_for_contract_verifier(tmp_path: Path):
    write_user_request(tmp_path, "原始需求全文")
    session = MagicMock()
    session.get_state.return_value = {}
    tracker = TeamContextTracker(
        team_backend=None,
        member_name=CONTRACT_VERIFIER_MEMBER_NAME,
        role=TeamRole.TEAMMATE,
        team_workspace_path=str(tmp_path),
        language="cn",
    )
    text = await tracker.pending_text(session)
    assert text is not None
    assert "原始需求全文" in text

    # Simulate committed baseline (MagicMock cannot await session.commit).
    session.get_state.return_value = {
        "user_request_emitted": True,
        "identity_emitted": True,
    }
    text_again = await tracker.pending_text(session)
    assert text_again is None or "原始需求全文" not in text_again


@pytest.mark.asyncio
async def test_tracker_skips_user_request_for_ordinary_worker(tmp_path: Path):
    write_user_request(tmp_path, "不该注入给 worker")
    session = MagicMock()
    session.get_state.return_value = {}
    tracker = TeamContextTracker(
        team_backend=None,
        member_name="worker-1",
        role=TeamRole.TEAMMATE,
        team_workspace_path=str(tmp_path),
        language="cn",
    )
    text = await tracker.pending_text(session)
    assert text is None or "不该注入给 worker" not in text
