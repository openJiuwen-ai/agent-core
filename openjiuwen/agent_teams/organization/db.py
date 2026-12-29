# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Shared DB helpers for organization task pool and message service."""

from __future__ import annotations

import asyncio
import json
import weakref
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import BigInteger, inspect, select, text, update
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlmodel import SQLModel

from openjiuwen.agent_teams.organization.schema import (
    ORG_TASK_LEGACY_STATUS_FAILURE_CODES,
    OrgInfoRecord,
    OrgTaskStatus,
    org_static_tables,
)
from openjiuwen.agent_teams.tools.database import TeamDatabase
from openjiuwen.agent_teams.tools.database.engine import DbSessions, retry_on_transient
from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import raise_error

_ORG_TASK_NEW_COLUMNS = (
    ("aggregation_json", "TEXT"),
    ("failure_code", "TEXT"),
    ("failure_reason", "TEXT"),
    ("failed_at", "BIGINT"),
    ("unclaimed_phase", "TEXT"),
    ("unclaimed_deadline_at", "BIGINT"),
    ("unclaimed_json", "TEXT"),
    ("recreated_from_task_id", "TEXT"),
    ("recreation_request_id", "TEXT"),
)


def ensure_org_static_tables(sync_conn: Connection, *, shared: bool = False) -> None:
    tables = org_static_tables(shared=shared)
    SQLModel.metadata.create_all(sync_conn, tables=tables)
    inspector = inspect(sync_conn)
    info_columns = {column["name"] for column in inspector.get_columns("org_info")}
    if "session_id" not in info_columns:
        session_id_type = OrgInfoRecord.__table__.c.session_id.type.compile(dialect=sync_conn.dialect)
        sync_conn.exec_driver_sql(f"ALTER TABLE org_info ADD COLUMN session_id {session_id_type}")
    if "unclaimed_task_policy_json" not in info_columns:
        sync_conn.exec_driver_sql("ALTER TABLE org_info ADD COLUMN unclaimed_task_policy_json TEXT")
    if shared and "profile_id" not in {column["name"] for column in inspector.get_columns("org_team_placement")}:
        sync_conn.exec_driver_sql("ALTER TABLE org_team_placement ADD COLUMN profile_id VARCHAR")
    if sync_conn.dialect.name == "postgresql":
        for table in tables:
            columns = {column["name"]: column["type"] for column in inspector.get_columns(table.name)}
            for column in table.columns:
                actual_type = columns.get(column.name)
                if (
                    isinstance(column.type, BigInteger)
                    and actual_type is not None
                    and not isinstance(actual_type, BigInteger)
                ):
                    sync_conn.exec_driver_sql(f'ALTER TABLE "{table.name}" ALTER COLUMN "{column.name}" TYPE BIGINT')
        info = OrgInfoRecord.__table__
        rows = sync_conn.execute(
            select(info.c.organization_id, info.c.metadata_json).where(info.c.session_id.is_(None))
        )
        for organization_id, metadata_json in rows:
            metadata = json_loads(metadata_json, {})
            session_id = metadata.get("session_id") if isinstance(metadata, dict) else None
            if isinstance(session_id, str) and session_id:
                sync_conn.execute(
                    update(info).where(info.c.organization_id == organization_id).values(session_id=session_id)
                )
    _ensure_org_task_columns(sync_conn)
    _ensure_org_summary_execution_columns(sync_conn)
    task_table = SQLModel.metadata.tables["org_task"]
    for index in task_table.indexes:
        if index.name in {"ix_org_task_unclaimed_due", "ix_org_task_recreation_request"}:
            index.create(sync_conn, checkfirst=True)


def _ensure_org_task_columns(sync_conn) -> None:
    """Backfill org_task columns and normalize legacy terminal statuses."""

    inspector = inspect(sync_conn)
    if "org_task" not in inspector.get_table_names():
        return
    columns = {col["name"] for col in inspector.get_columns("org_task")}
    for name, col_type in _ORG_TASK_NEW_COLUMNS:
        if name not in columns:
            sync_conn.exec_driver_sql(f"ALTER TABLE org_task ADD COLUMN {name} {col_type}")
    failed_status = OrgTaskStatus.FAILED.value
    for legacy_status, failure_code in ORG_TASK_LEGACY_STATUS_FAILURE_CODES.items():
        sync_conn.exec_driver_sql(
            f"UPDATE org_task SET status = '{failed_status}', "
            f"failure_code = '{failure_code.value}', "
            "failed_at = COALESCE(failed_at, updated_at) "
            f"WHERE status = '{legacy_status}' AND failure_code IS NULL"
        )


def _ensure_org_summary_execution_columns(sync_conn) -> None:
    """Add columns introduced after org_summary_execution was first created."""

    inspector = inspect(sync_conn)
    if "org_summary_execution" not in inspector.get_table_names():
        return
    columns = {col["name"] for col in inspector.get_columns("org_summary_execution")}
    if "updated_at" not in columns:
        sync_conn.exec_driver_sql("ALTER TABLE org_summary_execution ADD COLUMN updated_at BIGINT NOT NULL DEFAULT 0")


# ``DbSessions`` providers whose database already has the org static schema.
# Keyed by the provider rather than the ``TeamDatabase``: ``close()`` +
# ``initialize()`` builds a fresh provider over a fresh engine (a new
# ``:memory:`` database has no tables), so the mark must not survive it.
_ORG_SCHEMA_READY: weakref.WeakSet[DbSessions] = weakref.WeakSet()


async def _ensure_org_schema(sessions: DbSessions) -> None:
    """Create / migrate the org static tables once per ``DbSessions``.

    The DDL runs inside ``sessions.write()`` so it serialises with every DAO
    write of the same ``TeamDatabase``. A bare ``engine.begin()`` bypassed that
    lock: concurrent org lookups (``team.list`` polling, leader activation)
    each held a write-pool connection while parked on the SQLite file lock and
    exhausted the 2-connection pool (``QueuePool limit of size 2``).

    Must not be called from inside an open ``sessions.write()`` block: the
    write lock is non-reentrant, so the first call on a fresh database would
    deadlock. Org stores call ``initialize()`` before opening their writes.
    Transient errors are retried; once the budget is spent the last error is
    raised, since org reads and writes cannot work without these tables.
    """
    if sessions in _ORG_SCHEMA_READY:
        return

    async def _ddl_once() -> None:
        async with sessions.write() as session:
            # Re-check under the lock: a writer queued ahead may have done it.
            if sessions in _ORG_SCHEMA_READY:
                return
            conn = await session.connection()
            await conn.run_sync(ensure_org_static_tables)
            await session.commit()
        _ORG_SCHEMA_READY.add(sessions)

    await retry_on_transient(_ddl_once, label="ensure_org_static_tables")


class OrgDbContext:
    """Shared org DB bootstrap for task pool and message service."""

    def __init__(self, db: TeamDatabase) -> None:
        self.db = db

    async def initialize(self) -> DbSessions:
        """Ensure the org schema on the database's shared ``DbSessions``.

        Reuses ``TeamDatabase.sessions`` instead of building a second provider:
        a second ``DbSessions`` carries a second write lock, so org writes would
        race the DAO writes for the same small write pool. A closed database is
        never reopened: ``TeamDatabase.initialize()`` raises once it was closed.
        """
        await self.db.initialize()
        sessions = self.sessions
        await _ensure_org_schema(sessions)
        return sessions

    @property
    def sessions(self) -> DbSessions:
        """Return the database's current provider; never cached here.

        Reading it through ``TeamDatabase`` on every access means a holder can
        never keep writing on a provider (and write lock) the database dropped.
        """
        sessions = self.db.sessions
        if sessions is None:
            raise_error(
                StatusCode.AGENT_TEAM_STATE_INVALID,
                reason="TeamDatabase is not initialized or was closed",
            )
        return sessions


class PostgresOrgDbContext:
    """Organization-only connection pool owned by the hosting process."""

    def __init__(self, connection_string: str, *, name: str, initialize_schema: bool = False) -> None:
        url = make_url(connection_string)
        if url.drivername != "postgresql+asyncpg" or not url.database:
            raise ValueError("organization storage requires a postgresql+asyncpg URL with a database name")
        if not name.strip():
            raise ValueError("organization storage name cannot be empty")
        self.name = name.strip()
        self._initialize_schema = initialize_schema
        self._engine = create_async_engine(url, pool_pre_ping=True)
        self._sessions = DbSessions(async_sessionmaker(self._engine, expire_on_commit=False, autoflush=False))
        self._lifecycle_lock = asyncio.Lock()
        self._ready = False
        self._closed = False

    @property
    def sessions(self) -> DbSessions:
        if self._closed or not self._ready:
            raise RuntimeError("organization database is not initialized or was closed")
        return self._sessions

    async def initialize(self) -> DbSessions:
        async with self._lifecycle_lock:
            if self._closed:
                raise RuntimeError("organization database was closed")
            if not self._ready:
                if self._initialize_schema:
                    async with self._engine.begin() as conn:
                        await conn.execute(
                            text("SELECT pg_advisory_xact_lock(hashtextextended('openjiuwen:org:schema', 0))")
                        )
                        await conn.run_sync(ensure_org_static_tables, shared=True)
                else:
                    async with self._engine.connect() as conn:
                        await conn.run_sync(_check_pg_org_schema)
                self._ready = True
            return self._sessions

    async def close(self) -> None:
        from openjiuwen.agent_teams.organization.pool import remove_process_org_managers_for_context

        async with self._lifecycle_lock:
            if not self._closed:
                await self._engine.dispose()
                self._closed = True
                remove_process_org_managers_for_context(self)


def _check_pg_org_schema(conn: Connection) -> None:
    inspector = inspect(conn)
    for table in org_static_tables(shared=True):
        if not inspector.has_table(table.name):
            raise RuntimeError(f"organization schema is not ready: {table.name}")
        columns = {column["name"]: column["type"] for column in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name not in columns or (
                isinstance(column.type, BigInteger) and not isinstance(columns[column.name], BigInteger)
            ):
                raise RuntimeError(f"organization schema is not ready: {table.name}.{column.name}")


OrgStorage = OrgDbContext | PostgresOrgDbContext


class OrgSessionConflictError(ValueError):
    """The organization ID is already bound to another session."""


def resolve_org_storage(db: TeamDatabase | None, storage: OrgStorage | None) -> OrgStorage:
    if storage is not None:
        return storage
    if db is None:
        raise ValueError("organization storage or a TeamDatabase is required")
    return OrgDbContext(db)


@asynccontextmanager
async def organization_session(
    storage: OrgStorage,
    organization_id: str,
    session_id: str | None,
    *,
    write: bool = False,
    create: bool = False,
) -> AsyncIterator[AsyncSession]:
    """Scope shared DB operations to the owning session and serialize its writes."""
    sessions = storage.sessions
    async with (sessions.write() if write else sessions.read()) as session:
        if isinstance(storage, PostgresOrgDbContext):
            exists = await _check_shared_organization(session, organization_id, session_id, write=write)
            if not exists and write and not create:
                raise ValueError("organization has not been created")
        yield session


@asynccontextmanager
async def organization_cleanup_session(
    storage: OrgStorage,
    organization_id: str,
    session_id: str | None,
    *,
    db_session: AsyncSession | None = None,
) -> AsyncIterator[AsyncSession | None]:
    """Reuse the manager's transaction or skip cleanup if the shared organization is already gone."""
    if db_session is not None:
        yield db_session
        return
    async with storage.sessions.write() as session:
        if isinstance(storage, PostgresOrgDbContext):
            if not await _check_shared_organization(session, organization_id, session_id, write=True):
                yield None
                return
        yield session


async def _check_shared_organization(
    session: AsyncSession, organization_id: str, session_id: str | None, *, write: bool
) -> bool:
    """Check session ownership under the write lock or read snapshot and return whether the row exists."""
    if not session_id:
        raise ValueError("shared organization storage requires a session_id")
    if write:
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"openjiuwen:org:write:{organization_id}"},
        )
    else:
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
    result = await session.execute(
        select(OrgInfoRecord.session_id).where(OrgInfoRecord.organization_id == organization_id)
    )
    owner = result.one_or_none()
    if owner is not None and owner[0] != session_id:
        raise OrgSessionConflictError("organization belongs to a different session")
    return owner is not None


def json_dumps(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False)


def json_loads(value: str | None, default: Any) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return default


__all__ = [
    "OrgDbContext",
    "PostgresOrgDbContext",
    "ensure_org_static_tables",
    "json_dumps",
    "json_loads",
]
