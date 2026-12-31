# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Exercise shared membership rules without a PostgreSQL service."""

from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

from openjiuwen.agent_teams.organization import (
    OrgTaskCreator,
    OrgTeamPlacementSource,
    OrgTeamPlacementState,
    OrgTurnRoute,
    OrgTurnRoutes,
    PostgresOrgDbContext,
    TeamOrganizationManager,
    set_process_org_db_context_resolver,
)
from openjiuwen.agent_teams.organization import db as org_db
from openjiuwen.agent_teams.organization.pool import get_process_org_manager
from openjiuwen.agent_teams.organization.schema import OrgTeamPlacementRecord

pytest_plugins = ["tests.unit_tests.agent_teams.organization.test_task_pool"]


@pytest_asyncio.fixture
async def shared_org(active_organization_runtime, monkeypatch):
    runtime, agents, sid = active_organization_runtime
    runtime.set_local_node_id("a")
    db = agents["team-a"].team_backend.db
    await db.initialize()
    async with db.engine.begin() as conn:
        await conn.run_sync(org_db.ensure_org_static_tables, shared=True)
    # SQLite executes the actual placement and leader queries. Only the PostgreSQL
    # session lock and isolation setup are replaced here.
    storage = Mock(spec=PostgresOrgDbContext, sessions=db.sessions)
    storage.name = "shared"
    storage.initialize = AsyncMock(return_value=db.sessions)
    monkeypatch.setattr(org_db, "_check_shared_organization", AsyncMock(return_value=True))
    set_process_org_db_context_resolver(lambda session: storage if session == sid else None)
    try:
        org = get_process_org_manager(organization_id="org", session_id=sid, db=db)
        await org.initialize()
        async with db.sessions.write() as session:
            session.add(OrgTeamPlacementRecord(
                organization_id="org", session_id=sid, team_id="team-a", node_id="a",
                source=OrgTeamPlacementSource.EXISTING,
            ))
            await session.commit()
        yield org
    finally:
        set_process_org_db_context_resolver(None)


@pytest.mark.asyncio
async def test_turn_lookup_requires_an_unambiguous_organization(shared_org):
    sid = shared_org.session_id
    storage = shared_org.db_context
    other = TeamOrganizationManager(organization_id="other", session_id=sid, db_context=storage)
    await other.initialize()
    await other.placements.reserve(team_id="team-b", node_id="b", source=OrgTeamPlacementSource.EXISTING)
    routes = OrgTurnRoutes(storage)
    for org, team, node in ((shared_org, "team-a", "a"), (other, "team-b", "b")):
        await org.register_leader(team_id=team, leader_id=f"leader-{node}")
        await org.placements.mark_ready(team_id=team, node_id=node)
        route = OrgTurnRoute(session_id=sid, organization_id=org.organization_id, team_id=team,
                             node_id=node, turn_request_id="r", source="direct")
        await routes.start(route)
        await routes.question(route, "ask", "i", 1)

    with pytest.raises(ValueError, match="organization_id"):
        await routes.active(sid)
    with pytest.raises(ValueError, match="organization_id"):
        await routes.find(sid, team_id="team-a")
    assert [r.team_id for r in await routes.active(sid, organization_id="org")] == ["team-a"]
    assert await routes.find(sid, organization_id="org", team_id="team-b") is None
    assert (await routes.find(sid, organization_id="other", interaction_id="ask")).team_id == "team-b"
    async with storage.sessions.write() as db:
        db.add(OrgTurnRoute(session_id=sid, organization_id="org", team_id="team-a", node_id="old",
                            turn_request_id="stale", source="direct"))
        await db.commit()
    assert await routes.find(sid, organization_id="org", turn_request_id="stale") is None
    await shared_org.placements.begin_detach()
    assert not await routes.active(sid, organization_id="org")
    assert (await routes.find(sid, organization_id="other", interaction_id="ask")).node_id == "b"


@pytest.mark.asyncio
async def test_shared_work_requires_ready_leader(shared_org):
    org = shared_org
    pool = org.task_pool
    leader = dict(team_id="team-a", leader_id="leader")
    with pytest.raises(ValueError, match="active placement"):
        await org.register_leader(team_id="absent", leader_id="other")
    await org.register_leader(**leader)
    creator = OrgTaskCreator(creator_type="team_leader", organization_id="org", team_id="team-a", creator_id="leader")
    task = dict(title="test", description="test", required_capabilities=["analysis"], created_by=creator)
    assert not (await pool.create_task(**task)).ok
    assert not (await org.get_organization()).leaders
    assert "not a ready" in (await pool.claim_task(task_id="root", team_id="team-a")).reason
    rejected = await pool.delegate_task(task_id="root", from_team_id="team-a", to_team_id="other")
    assert not rejected.ok and "not a ready" in rejected.reason
    await org.placements.mark_ready(team_id="team-a", node_id="a")
    assert [row.team_id for row in (await org.get_organization()).leaders] == ["team-a"]
    wrong_session = TeamOrganizationManager(organization_id="org", session_id="other", db_context=org.db_context)
    assert not (await wrong_session.get_organization()).leaders
    assert not await pool.find_organization_ids_for_team(
        None, "team-a", db_context=org.db_context, session_id=org.session_id, node_id="b",
    )
    assert (await pool.create_task(task_id="root", **task)).ok
    assert (await pool.claim_task(task_id="root", team_id="team-a")).ok
    other = TeamOrganizationManager(organization_id="other", session_id=org.session_id, db_context=org.db_context)
    await other.initialize()
    assert (await other.dissolve_organization())["organization"] == 1
    with pytest.raises(ValueError, match="awaiting detachment"):
        await pool.release_membership()
    await org.placements.begin_detach()
    with pytest.raises(ValueError, match="active placement"):
        await org.register_leader(**leader)
    assert not (await pool.start_task(task_id="root", team_id="team-a")).ok
    assert not (await org.get_organization()).leaders


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["workspace", "subscribe"])
async def test_failed_binding_does_not_keep_local_membership(
    shared_org, active_organization_runtime, monkeypatch, failure,
):
    runtime, agents, sid = active_organization_runtime
    backend = agents["team-a"].team_backend
    args = dict(organization_id="org", team_id="team-a", session_id=sid)
    with monkeypatch.context() as patch:
        target = "openjiuwen.agent_teams.organization.workspace.OrganizationWorkspaceManager.initialize"
        error = AsyncMock(side_effect=OSError("unavailable"))
        if failure == "workspace":
            patch.setattr(target, error)
        else:
            patch.setattr(runtime, "_subscribe_team_events", error)
        with pytest.raises(OSError, match="unavailable"):
            await runtime.bind_placed_team(**args)
    assert backend.org_task_manager is backend.org_message_service is None
    assert getattr(backend, "organization_workspace_manager", None) is None
    assert (sid, "team-a") not in runtime._team_organizations
    assert (await shared_org.placements.get("team-a")).state == OrgTeamPlacementState.PENDING
    await runtime.bind_placed_team(**args)
    runtime._team_organizations.pop((sid, "team-a"))
    await runtime.detach_placed_team(**dict(args, organization_id="other"))
    assert backend.org_task_manager is shared_org.task_pool
    # The replacement harness may no longer expose rail operations.
    backend.organization_workspace_rail_key = ("org", sid)
    await runtime.detach_placed_team(**args)
    assert backend.org_task_manager is backend.org_message_service is None
    assert backend.organization_workspace_rail_key is None


@pytest.mark.asyncio
async def test_workspace_unbind_removes_native_rails_and_allows_rebind(shared_org, active_organization_runtime):
    from openjiuwen.agent_teams.harness import NativeHarness, TeamHarness
    from openjiuwen.agent_teams.organization.runtime import _SummaryCloseoutRail
    from openjiuwen.agent_teams.organization.workspace_rail import OrganizationWorkspaceRail
    from openjiuwen.core.single_agent.prompts.builder import SystemPromptBuilder
    from tests.unit_tests.agent_teams.harness.fixtures import make_spec

    runtime, agents, sid = active_organization_runtime
    agent = agents["team-a"]
    backend = agent.team_backend
    spec = make_spec()
    native = NativeHarness(spec)
    native.system_prompt_builder = SystemPromptBuilder()
    harness = TeamHarness(spec, None, native, role=None, member_name=agent.member_name)
    backend.organization_workspace_rail_key = None
    args = dict(organization_id=shared_org.organization_id, team_id=backend.team_name, session_id=sid)
    agent.harness = harness
    await runtime.bind_placed_team(**args)
    old, = harness.find_rails(OrganizationWorkspaceRail)
    native.remove_pending_rail(old)
    await harness.register_rail(old)
    harness.add_rail(_SummaryCloseoutRail(backend.team_name))
    assert native.system_prompt_builder.has_section("organization_workspace")

    await runtime.detach_placed_team(**args)
    assert backend.organization_workspace_rail_key is None
    assert not harness.find_rails(OrganizationWorkspaceRail)
    assert not harness.find_rails(_SummaryCloseoutRail)
    assert not native.system_prompt_builder.has_section("organization_workspace")
    await runtime.bind_placed_team(**args)
    new, = harness.find_rails(OrganizationWorkspaceRail)
    assert new is not old
    await runtime.detach_placed_team(**args)
