# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from openjiuwen.agent_teams.experts.bound_group import BoundAgentGroup, BoundGroupMember
from openjiuwen.agent_teams.rails.team_context import ExpertBinding
from openjiuwen.agent_teams.tools.team import TeamBackend
from openjiuwen.agent_teams.tools.tool_expert import ExpertTemplateResolver, ExpertUnavailable
from openjiuwen.agent_teams.tools.tool_factory import create_team_tools
from openjiuwen.agent_teams.tools.tool_task import _resolve_inline_experts


def _bound_group() -> BoundAgentGroup:
    member = BoundGroupMember(
        name="analyst",
        display_name="Analyst",
        desc="Runs structured analysis",
        persona="You are an analyst.",
    )
    return BoundAgentGroup(name="analytics-team", members=(member,))


@pytest.mark.asyncio
async def test_resolver_restricts_experts_to_bound_group() -> None:
    catalog = MagicMock()
    resolver = ExpertTemplateResolver(
        catalog=catalog,
        language="en",
        bound_group=_bound_group(),
        restrict_to_bound_group=True,
    )

    resolved = await resolver.resolve("analyst", None)
    assert resolved.ref.group == "analytics-team"
    assert resolved.ref.name == "analyst"

    with pytest.raises(ExpertUnavailable, match="bound AgentGroup"):
        await resolver.resolve("analyst", "other-group")

    unbound_resolver = ExpertTemplateResolver(
        catalog=catalog,
        language="en",
        bound_group=None,
        restrict_to_bound_group=True,
    )
    with pytest.raises(ExpertUnavailable, match="bound AgentGroup"):
        await unbound_resolver.resolve("analyst", None)


@pytest.mark.asyncio
async def test_inline_expert_resolution_rejects_ad_hoc_member_when_restricted() -> None:
    resolver = ExpertTemplateResolver(
        catalog=MagicMock(),
        language="en",
        bound_group=_bound_group(),
        restrict_to_bound_group=True,
    )
    templates, error = await _resolve_inline_experts(
        [{"title": "T1", "member": {"member_name": "m1"}}],
        resolver,
    )
    assert templates == {}
    assert error is not None
    assert "bound AgentGroup" in error


def test_create_team_tools_hides_ad_hoc_spawn_tools_when_restricted() -> None:
    backend = TeamBackend(
        team_name="t1",
        member_name="leader",
        is_leader=True,
        db=MagicMock(),
        messager=AsyncMock(),
    )
    tools = create_team_tools(
        role="leader",
        agent_team=backend,
        expert_catalog=MagicMock(),
        expert_binding=ExpertBinding(bound_group=_bound_group(), restrict_to_bound_group=True),
        lang="en",
    )
    names = {tool.card.name for tool in tools}
    assert "spawn_expert" in names
    assert "spawn_teammate" not in names
    assert "spawn_bridge_agent" not in names
    assert "swarmflow" not in names


@pytest.mark.asyncio
async def test_restrict_to_bound_group_fails_closed_without_expert_catalog() -> None:
    backend = TeamBackend(
        team_name="t1",
        member_name="leader",
        is_leader=True,
        db=MagicMock(),
        messager=AsyncMock(),
    )
    tools = create_team_tools(
        role="leader",
        agent_team=backend,
        expert_catalog=None,
        expert_binding=ExpertBinding(bound_group=_bound_group(), restrict_to_bound_group=True),
        dispatch_mode="scheduled",
        lang="en",
    )
    names = {tool.card.name for tool in tools}
    assert "spawn_teammate" not in names
    assert "spawn_bridge_agent" not in names
    assert "swarmflow" not in names

    templates, error = await _resolve_inline_experts(
        [{"title": "T1", "member": {"member_name": "m1"}}],
        None,
        restrict_to_bound_group=True,
    )
    assert templates == {}
    assert error is not None
    assert "bound AgentGroup" in error
