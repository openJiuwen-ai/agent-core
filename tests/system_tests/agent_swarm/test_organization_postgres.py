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

from openjiuwen.agent_teams.organization import OrgTaskCreator, PostgresOrgDbContext, TeamOrganizationManager
from openjiuwen.agent_teams.organization.db import OrgSessionConflictError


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
        await a.register_leader(team_id="A", leader_id="leader-a")
        await b.register_leader(team_id="B", leader_id="leader-b")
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
async def test_legacy_timestamp_migration_preserves_session_binding(postgres_url):
    bootstrap = PostgresOrgDbContext(postgres_url, name="bootstrap", initialize_schema=True)
    try:
        await bootstrap.initialize()
        async with bootstrap.sessions.write() as session:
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
