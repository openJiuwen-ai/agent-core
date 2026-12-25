# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""The team Ops build handler contributes its read-only namespace."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from openjiuwen.agent_teams.extensions.ops import TeamSummary
from openjiuwen.core.events import Event, ExtensionEventBus
from openjiuwen.core.events.types import OPS_BUILD_EVENT_TYPE, SessionContext
from openjiuwen.extensions.ops_build_handlers import team as team_ops


class _View:
    hide_dm = False

    async def team_info(self):
        return SimpleNamespace(team_name="t1", display_name="Team 1")


class _Resolver:
    async def resolve(self, session_id: str | None, team_name: str):
        return _View() if session_id == "session-1" and team_name == "t1" else None

    async def list_teams(self):
        return [TeamSummary("t1", "Team 1", "leader", 1, 2, 1)]


@pytest.mark.asyncio
async def test_team_ops_namespace_is_added_during_ops_build() -> None:
    bus = ExtensionEventBus()
    team_ops.register(bus, _Resolver())

    builder = await bus.trigger(Event(OPS_BUILD_EVENT_TYPE, None))
    ops = builder.build(session_context=SessionContext("session-1"))

    info = await ops.team.info(team_name="t1")
    assert info.team_name == "t1"
    teams = await ops.team.list()
    assert teams == [TeamSummary("t1", "Team 1", "leader", 1, 2, 1)]
