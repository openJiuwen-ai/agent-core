# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Organization storage tests against an isolated, real PostgreSQL database."""

import asyncio
import os
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import Manager
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from openjiuwen.agent_teams.organization import (
    OrgTaskCreator,
    OrgTeamPlacementSource,
    OrgTeamPlacementState,
    OrgTurnRoute,
    OrgTurnRoutes,
    OrganizationRuntimeManager,
    PostgresOrgDbContext,
    TeamOrganizationManager,
    list_team_placements,
    set_process_org_db_context_resolver,
)
from openjiuwen.agent_teams.organization.db import OrgSessionConflictError
from openjiuwen.agent_teams.organization.pool import get_process_org_manager

pytest_plugins = ["tests.unit_tests.agent_teams.organization.test_task_pool"]


@pytest_asyncio.fixture
async def postgres_url():
    dsn = os.environ.get("OPENJIUWEN_TEST_ORG_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set OPENJIUWEN_TEST_ORG_POSTGRES_DSN for a PostgreSQL role with CREATEDB")
    pytest.importorskip("asyncpg")
    url = make_url(dsn)
    name = f"org_test_{uuid4().hex}"
    admin = create_async_engine(url, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as conn:
            await conn.execute(text(f'CREATE DATABASE "{name}"'))
        try:
            yield url.set(database=name).render_as_string(hide_password=False)
        finally:
            async with admin.connect() as conn:
                await conn.execute(text(f'DROP DATABASE "{name}"'))
    finally:
        await admin.dispose()


@pytest.mark.asyncio
async def test_turn_routing_across_process_connections(postgres_url):
    owner = PostgresOrgDbContext(postgres_url, name="owner", initialize_schema=True)
    worker = PostgresOrgDbContext(postgres_url, name="worker")
    try:
        org = TeamOrganizationManager(organization_id="org", session_id="s", db_context=owner)
        await org.initialize()
        a, b = OrgTurnRoutes(owner), OrgTurnRoutes(worker)
        route = OrgTurnRoute(session_id="s", organization_id="org", team_id="B", node_id="b",
                             turn_request_id="r", source="direct")
        await org.placements.reserve(team_id="B", node_id="b", source=OrgTeamPlacementSource.EXISTING)
        await org.register_leader(team_id="B", leader_id="leader-b")
        with pytest.raises(ValueError, match="not ready"):
            await b.start(route)
        await org.placements.mark_ready(team_id="B", node_id="b")
        with pytest.raises(ValueError, match="not ready"):
            await b.start(route.model_copy(update={"node_id": "a"}))
        await b.start(route)
        with pytest.raises(ValueError, match="duplicate"):
            await b.start(route)
        with pytest.raises(ValueError, match="sequence"):
            await b.question(route, "ask", "i", 0)
        await b.question(route, "ask", "i", 1)
        assert await a.find("other", interaction_id="ask") is None
        with pytest.raises(OrgSessionConflictError):
            await a.active("other", organization_id="org")
        with pytest.raises(OrgSessionConflictError):
            await a.finish(route.model_copy(update={"session_id": "other"}))
        assert [r.team_id for r in await a.active("s")] == ["B"]
        pending = await a.find("s", interaction_id="ask")
        assert pending.node_id == "b" and pending.turn_request_id == "r"
        with pytest.raises(ValueError, match="expired"):
            await b.resume(pending, "ask", "wrong")
        results = await asyncio.gather(a.resume(pending, "ask", "i"), b.resume(pending, "ask", "i"),
                                       return_exceptions=True)
        assert results.count(None) == 1 and sum(isinstance(r, ValueError) for r in results) == 1
        with pytest.raises(ValueError, match="expired"):
            await b.question(route, "replay", "i", 1)
        async with a.history(route, 5) as first:
            assert first
        async with a.history(route, 5) as duplicate:
            assert not duplicate
        await b.finish(route)
        assert not await a.active("s")
        assert await a.find("s", team_id="B") is None
        await b.start(route.model_copy(update={"turn_request_id": "new"}))
        await b.expire_node("a")
        assert (await a.find("s", team_id="B")).turn_request_id == "new"
        await b.expire_node("b")
        assert await a.find("s", team_id="B") is None
        await worker.close()
        with pytest.raises(RuntimeError, match="closed"):
            await b.active("s")
    finally:
        await worker.close()
        await owner.close()


@pytest.mark.asyncio
async def test_processes_share_tasks_and_leader_mail(postgres_url, monkeypatch):
    owner = PostgresOrgDbContext(postgres_url, name="owner", initialize_schema=True)
    worker = PostgresOrgDbContext(postgres_url, name="worker")
    try:
        with pytest.raises(RuntimeError, match="schema is not ready"):
            await worker.initialize()
        await owner.initialize()
        await worker.initialize()
        async with worker.sessions.read() as session:
            assert await session.scalar(text("SELECT to_regclass('team_info')")) is None

        a = TeamOrganizationManager(organization_id="org", session_id="s", db_context=owner)
        b = TeamOrganizationManager(organization_id="org", session_id="s", db_context=worker)
        await a.initialize()
        for manager, team_id in ((a, "A"), (b, "B")):
            await manager.placements.reserve(team_id=team_id, node_id=team_id, source=OrgTeamPlacementSource.EXISTING)
            await manager.register_leader(team_id=team_id, leader_id=f"leader-{team_id.lower()}")
            await manager.placements.mark_ready(team_id=team_id, node_id=team_id)
        assert await b.task_pool.find_organization_ids_for_team(None, "B", db_context=worker, session_id="s") == ["org"]
        assert await b.task_pool.find_organization_ids_for_team(None, "B", db_context=worker, session_id="other") == []

        created = await a.task_pool.create_task(
            title="Research", description="Read the report", required_capabilities=["research"],
            created_by=OrgTaskCreator(organization_id="org", creator_id="leader-a", team_id="A"),
        )
        assert created.ok and created.task.created_at > 2**31
        task_id = created.task.task_id
        assert (await b.task_pool.get_task(task_id)).task_id == task_id
        with Manager() as processes, ProcessPoolExecutor(max_workers=1) as executor:
            start = processes.Barrier(2)
            peer = asyncio.get_running_loop().run_in_executor(executor, _read_and_claim, postgres_url, task_id, start)
            await asyncio.to_thread(start.wait, 40)
            outcome, (pid, seen_task_id, claimed_remotely) = await asyncio.gather(
                a.task_pool.claim_task(task_id=task_id, team_id="A"),
                peer,
            )
        assert pid != os.getpid() and seen_task_id == task_id
        assert outcome.ok != claimed_remotely
        winner = "A" if outcome.ok else "B"
        assert (await b.task_pool.get_task(task_id)).assignment.team_id == winner

        sent = await a.message_service.send_leader_message(
            from_team_id="A", from_leader_id="leader-a", to_team_id="B", content="ready",
        )
        assert sent.ok
        received = await b.message_service.get_leader_message(message_id=sent.data["message_id"], team_id="B")
        assert received["content"] == "ready"

        await a.placements.begin_detach()
        with pytest.raises(ValueError, match="membership is being detached"):
            await b.initialize()
        with pytest.raises(ValueError, match="awaiting detachment"):
            await b.task_pool.release_membership()
        with pytest.raises(ValueError, match="awaiting detachment"):
            await a.dissolve_organization()
        for team_id in ("A", "B"):
            await a.placements.complete_detach(team_id=team_id, node_id=team_id)
        with monkeypatch.context() as patch:
            patch.setattr(a.task_pool, "dissolve_organization", AsyncMock(side_effect=RuntimeError("stop delete")))
            with pytest.raises(RuntimeError, match="stop delete"):
                await a.dissolve_organization()
        assert (await a.dissolve_organization())["leader_messages"] == 1
        assert await b.get_organization() is None
    finally:
        await asyncio.gather(owner.close(), worker.close())


def _read_and_claim(url: str, task_id: str, start) -> tuple[int, str, bool]:
    async def run() -> tuple[int, str, bool]:
        storage = PostgresOrgDbContext(url, name="other-process")
        try:
            manager = TeamOrganizationManager(organization_id="org", session_id="s", db_context=storage)
            task = await manager.task_pool.get_task(task_id)
            start.wait(40)
            result = await manager.task_pool.claim_task(task_id=task_id, team_id="B")
            return os.getpid(), task.task_id, result.ok
        finally:
            await storage.close()

    return asyncio.run(run())


@pytest.mark.asyncio
async def test_concurrent_creation_preserves_first_owner(postgres_url):
    a = PostgresOrgDbContext(postgres_url, name="a", initialize_schema=True)
    b = PostgresOrgDbContext(postgres_url, name="b")
    try:
        await a.initialize()
        await b.initialize()
        managers = [TeamOrganizationManager(organization_id="org", session_id="s", db_context=db) for db in (a, b)]
        assert await asyncio.gather(*(m.get_organization() for m in managers)) == [None, None]
        results = await asyncio.gather(
            managers[0].initialize(metadata={"owner_team_id": "A"}),
            managers[1].initialize(metadata={"owner_team_id": "B"}),
            return_exceptions=True,
        )
        owner = (await managers[0].get_organization()).owner_team_id
        winner = ["A", "B"].index(owner)
        assert results[winner].owner_team_id == owner
        assert isinstance(results[1 - winner], ValueError)
        assert f"already belongs to team: {owner}" in str(results[1 - winner])
        identity = {"owner_team_id": owner, "owner_leader_id": "leader"}
        await managers[winner].initialize(metadata=identity)
        updated = await managers[winner].initialize(metadata={"label": "updated"})
        assert updated.metadata == {**identity, "label": "updated"}
        await managers[winner].task_pool.release_membership()
        assert (await managers[0].initialize(metadata={"owner_team_id": "C"})).owner_team_id == "C"
    finally:
        await asyncio.gather(a.close(), b.close())


@pytest.mark.asyncio
async def test_cleanup_is_idempotent_and_session_scoped(postgres_url):
    db = PostgresOrgDbContext(postgres_url, name="owner", initialize_schema=True)
    try:
        manager = TeamOrganizationManager(organization_id="org", session_id="s", db_context=db)
        other = TeamOrganizationManager(organization_id="org", session_id="other", db_context=db)
        await manager.initialize()
        with pytest.raises(OrgSessionConflictError):
            await other.dissolve_organization()
        with pytest.raises(OrgSessionConflictError):
            await other.placements.begin_detach()
        deleted = await manager.dissolve_organization()
        assert deleted["organization"] == 1
        assert await manager.dissolve_organization() == dict.fromkeys(deleted, 0)
        await manager.task_pool.release_membership()
        assert await manager.message_service.purge_organization() == 0
        assert await manager.task_pool.dissolve_organization() == dict.fromkeys(deleted.keys() - {"leader_messages"}, 0)
        with pytest.raises(ValueError, match="organization has not been created"):
            await manager.register_leader(team_id="A", leader_id="leader-a")
        assert await manager.get_organization() is None
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_legacy_timestamp_migration_preserves_session_binding(postgres_url):
    bootstrap = PostgresOrgDbContext(postgres_url, name="bootstrap", initialize_schema=True)
    try:
        await bootstrap.initialize()
        async with bootstrap.sessions.write() as session:
            await session.execute(text("DROP TABLE org_team_placement"))
            await session.execute(text("ALTER TABLE org_info ALTER COLUMN created_at TYPE INTEGER"))
            await session.execute(text("ALTER TABLE org_info DROP COLUMN session_id"))
            await session.execute(text(
                "INSERT INTO org_info (organization_id, metadata_json, created_at, updated_at) "
                "VALUES ('org', :metadata, 1, 1)"
            ), {"metadata": '{"session_id": "s"}'})
            await session.commit()
    finally:
        await bootstrap.close()

    migrated = PostgresOrgDbContext(postgres_url, name="migrated", initialize_schema=True)
    try:
        await migrated.initialize()
        async with migrated.sessions.read() as session:
            row = (await session.execute(text(
                "SELECT created_at, pg_typeof(created_at)::text, session_id FROM org_info"
            ))).one()
            assert tuple(row) == (1, "bigint", "s")

        wrong_session = TeamOrganizationManager(organization_id="org", session_id="other", db_context=migrated)
        with pytest.raises(OrgSessionConflictError):
            await wrong_session.initialize()
        right_session = TeamOrganizationManager(organization_id="org", session_id="s", db_context=migrated)
        assert (await right_session.get_organization()).organization_id == "org"
    finally:
        await migrated.close()


@pytest.mark.asyncio
async def test_owner_placement_conflict_rolls_back_organization(postgres_url, active_organization_runtime):
    owner, agents, session_id = active_organization_runtime
    other = OrganizationRuntimeManager(owner._team_runtime_manager)
    owner.set_local_node_id("node-a")
    other.set_local_node_id("node-b")
    storage = PostgresOrgDbContext(postgres_url, name="owner", initialize_schema=True)
    set_process_org_db_context_resolver(lambda sid: storage if sid == session_id else None)
    args = dict(organization_id="org", owner_team_id="team-a", session_id=session_id)
    try:
        await owner.create_organization(**args, display_name="original")
        with pytest.raises(ValueError, match="conflicts with its existing reservation"):
            await other.create_organization(**args, display_name="changed")
        manager = get_process_org_manager(
            organization_id="org", session_id=session_id, db=agents["team-a"].team_backend.db,
        )
        assert (await manager.get_organization()).display_name == "original"
        assert (await manager.placements.get("team-a")).node_id == "node-a"
        competing = TeamOrganizationManager(organization_id="other", session_id=session_id, db_context=storage)
        with pytest.raises(ValueError, match="already placed in another organization"):
            await competing.initialize(metadata={"owner_team_id": "team-a"}, owner_node_id="node-b")
        assert await competing.get_organization() is None
    finally:
        await other.close()
        await owner.close()
        set_process_org_db_context_resolver(None)
        await storage.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup", ["release_membership", "dissolve_organization"])
async def test_shared_placement_controls_routing_and_recovery(postgres_url, active_organization_runtime, cleanup):
    owner_runtime, agents, session_id = active_organization_runtime
    worker = OrganizationRuntimeManager(owner_runtime._team_runtime_manager)
    storage = PostgresOrgDbContext(postgres_url, name="placement", initialize_schema=True)
    set_process_org_db_context_resolver(lambda sid: storage if sid == session_id else None)
    owner_runtime.set_local_node_id("node-a")
    worker.set_local_node_id("node-b")
    owner, team = "team-a", "team-b"
    try:
        await owner_runtime.create_organization(organization_id="org", owner_team_id=owner, session_id=session_id)
        manager = get_process_org_manager(
            organization_id="org", session_id=session_id, db=agents[owner].team_backend.db,
        )
        placement = manager.placements
        fields = dict(node_id="node-b", source=OrgTeamPlacementSource.PACKAGE, agent_group_name="research")
        first = await placement.reserve(team_id=team, **fields)
        assert await placement.reserve(team_id="retry-id", **fields) == first
        competing = TeamOrganizationManager(organization_id="other-org", session_id=session_id, db_context=storage)
        await competing.initialize()
        with pytest.raises(ValueError, match="already placed in another organization"):
            await competing.placements.reserve(team_id=team, **fields)
        await manager.register_leader(team_id=team, leader_id=f"leader-{team}")
        assert {leader.team_id for leader in (await manager.get_organization()).leaders} == {owner}
        assert team not in {row["team_id"] for row in await owner_runtime.list_available_teams(session_id=session_id)}
        assert not await worker.ensure_team_binding(team_id=team, session_id=session_id)
        with pytest.raises(ValueError, match="no active placement"):
            await owner_runtime.bind_placed_team(organization_id="org", team_id=team, session_id=session_id)

        create = dict(
            title="Research", description="Read the report", required_capabilities=["research"],
            created_by=OrgTaskCreator(organization_id="org", creator_id=f"leader-{owner}", team_id=owner),
        )
        broadcast = dict(from_team_id=owner, from_leader_id=f"leader-{owner}", content="ready")
        assert not (await manager.task_pool.create_task(**create, delegated_to_team_id=team)).ok
        assert not (await manager.message_service.send_leader_message(**broadcast)).ok

        joined = await worker.bind_placed_team(organization_id="org", team_id=team, session_id=session_id)
        assert {leader.team_id for leader in joined.leaders} == {owner, team}
        assert not await owner_runtime.ensure_team_binding(team_id=team, session_id=session_id)
        delegated = await manager.task_pool.create_task(**create, delegated_to_team_id=team)
        assert delegated.ok
        assert (await manager.message_service.send_leader_message(**broadcast)).ok
        assert (await manager.message_service.send_leader_message(
            from_team_id="__organization__", from_leader_id="__organization__",
            to_team_id=team, content="Summary Team provisioning failed",
        )).ok

        routes = OrgTurnRoutes(storage)
        route = OrgTurnRoute(session_id=session_id, organization_id="org", team_id=team, node_id="node-b",
                             turn_request_id="r", source="direct")
        await routes.start(route)
        await routes.question(route, "ask", "i", 1)
        await routes.start(route.model_copy(update={"turn_request_id": "background", "source": "background"}))
        finish = getattr(owner_runtime, cleanup)
        args = dict(organization_id="org", owner_team_id=owner, session_id=session_id)
        scanner = owner_runtime._unclaimed_services[session_id, "org"]
        with pytest.raises(ValueError, match="remote teams awaiting detachment"):
            await finish(**args)
        assert (await placement.get(owner)).state == OrgTeamPlacementState.READY
        assert not (await manager.get_organization()).metadata.get("membership_dissolving")
        pending = await routes.find(session_id, organization_id="org", interaction_id="ask")
        assert pending is not None
        await placement.begin_detach()
        assert not await routes.active(session_id, organization_id="org")
        assert await routes.find(session_id, organization_id="org", interaction_id="ask") is None
        with pytest.raises(ValueError, match="expired"):
            await routes.resume(pending, "ask", "i")
        with pytest.raises(ValueError, match="not ready"):
            await routes.start(route.model_copy(update={"turn_request_id": "late"}))
        async with storage.sessions.read() as db:
            states = await db.scalars(text("SELECT status FROM org_turn_route WHERE organization_id = 'org'"))
            assert states.all() == ["expired", "expired"]
        with pytest.raises(ValueError, match="remote teams awaiting detachment"):
            await finish(**args)
        assert agents[owner].team_backend.org_task_manager is manager.task_pool
        assert owner_runtime._unclaimed_services[session_id, "org"] is scanner
        assert (await placement.get(owner)).state == OrgTeamPlacementState.PENDING_DETACH
        rows = await list_team_placements(storage, node_id="node-b")
        assert [(row.team_id, row.state) for row in rows] == [(team, OrgTeamPlacementState.PENDING_DETACH)]
        assert not await worker.ensure_team_binding(team_id=team, session_id=session_id)
        assert not (await manager.task_pool.create_task(**create, delegated_to_team_id=team)).ok
        assert not (await manager.task_pool.start_task(task_id=delegated.task.task_id, team_id=team)).ok
        with pytest.raises(ValueError, match="cannot be marked ready"):
            await placement.mark_ready(team_id=team, node_id="node-b")
        await worker.detach_placed_team(organization_id="org", team_id=team, session_id=session_id)
        assert await placement.complete_detach(team_id=team, node_id="node-b")
        assert not await placement.complete_detach(team_id=team, node_id="node-b")
        await finish(**args)
        if cleanup == "release_membership":
            released = await manager.get_organization()
            assert released.owner_team_id is None and not released.metadata.get("membership_dissolving")
            assert not await routes.active(session_id, organization_id="org")
            with pytest.raises(ValueError, match="not ready"):
                await routes.start(route.model_copy(update={"turn_request_id": "after-release"}))
            assert await manager.task_pool.get_task(delegated.task.task_id) is not None
            await manager.dissolve_organization()
        await owner_runtime.release_membership(organization_id="org", owner_team_id=owner, session_id=session_id)
        assert await manager.get_organization() is None
    finally:
        await worker.close()
        await owner_runtime.close()
        set_process_org_db_context_resolver(None)
        await storage.close()
