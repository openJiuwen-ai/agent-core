# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""The read-only team Ops resolver works over the local 0.1.16 team database."""

from __future__ import annotations

import pytest

from openjiuwen.agent_teams.context import reset_session_id, set_session_id
from openjiuwen.agent_teams.extensions.resolver import DatabaseResolver
from openjiuwen.agent_teams.tools.database import DatabaseConfig, DatabaseType, TeamDatabase
from openjiuwen.core.single_agent import AgentCard


@pytest.mark.asyncio
async def test_database_resolver_lists_teams_and_reads_members() -> None:
    token = set_session_id("team-ops-session")
    db = TeamDatabase(DatabaseConfig(db_type=DatabaseType.SQLITE, connection_string=":memory:"))
    try:
        await db.initialize()
        await db.team.create_team(
            team_name="team-one",
            display_name="Team One",
            leader_member_name="leader",
        )
        await db.member.create_member(
            member_name="leader",
            team_name="team-one",
            display_name="Leader",
            agent_card=AgentCard(name="LeaderAgent").model_dump_json(),
            status="ready",
            role="leader",
        )

        async def factory():
            return db

        resolver = DatabaseResolver(factory, hide_dm=True)
        view = await resolver.resolve("team-ops-session", "team-one")
        assert view is not None
        assert view.hide_dm is True

        info = await view.team_info()
        assert info is not None
        assert info.team_name == "team-one"
        assert info.display_name == "Team One"

        members = await view.members()
        assert [member.member_name for member in members] == ["leader"]
        assert members[0].cli_agent is None

        assert await view.tasks() == []
        assert await view.messages() == []
        assert await resolver.resolve("team-ops-session", "missing") is None

        summaries = await resolver.list_teams()
        assert len(summaries) == 1
        assert summaries[0].team_name == "team-one"
        assert summaries[0].member_count == 1
    finally:
        await db.close()
        reset_session_id(token)
