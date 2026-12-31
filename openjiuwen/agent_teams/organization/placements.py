# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Persist and enforce team placement for shared organizations."""

from sqlalchemy import Select, delete, exists, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col

from openjiuwen.agent_teams.organization.db import (
    OrgStorage,
    PostgresOrgDbContext,
    json_dumps,
    json_loads,
    organization_cleanup_session,
    organization_session,
)
from openjiuwen.agent_teams.organization.schema import (
    OrgInfoRecord,
    OrgLeaderRecord,
    OrgTeamPlacement,
    OrgTeamPlacementRecord,
    OrgTeamPlacementSource,
    OrgTeamPlacementState,
    OrgTurnRoute,
)

DISSOLVING = "membership_dissolving"


def filter_ready_leaders(
    query: Select, storage: OrgStorage, session_id: str | None, *, node_id: str | None = None,
) -> Select:
    """Apply the same shared roster rule to every leader query."""
    if not isinstance(storage, PostgresOrgDbContext):
        return query
    placement = OrgTeamPlacementRecord
    ready = select(placement).where(
        col(placement.organization_id) == col(OrgLeaderRecord.organization_id),
        col(placement.team_id) == col(OrgLeaderRecord.team_id),
        col(placement.session_id) == session_id,
        col(placement.state) == OrgTeamPlacementState.READY,
    )
    if node_id is not None:
        ready = ready.where(col(placement.node_id) == node_id)
    return query.where(exists(ready))


async def list_team_placements(
    storage: PostgresOrgDbContext, *, node_id: str | None = None, session_id: str | None = None,
) -> list[OrgTeamPlacement]:
    """Include pending detachments so a restarted node can clean them up."""
    if not node_id and not session_id:
        raise ValueError("node_id or session_id is required to list team placements")
    sessions = await storage.initialize()
    query = select(OrgTeamPlacementRecord).order_by(col(OrgTeamPlacementRecord.team_id))
    if node_id is not None:
        query = query.where(col(OrgTeamPlacementRecord.node_id) == node_id)
    if session_id is not None:
        query = query.where(col(OrgTeamPlacementRecord.session_id) == session_id)
    async with sessions.read() as session:
        return [OrgTeamPlacement.model_validate(row) for row in (await session.scalars(query)).all()]


async def reserve_placement(session: AsyncSession, placement: OrgTeamPlacement) -> OrgTeamPlacement:
    """Reserve a team inside the caller's locked organization transaction."""
    org_id = placement.organization_id
    row = await session.get(OrgTeamPlacementRecord, (org_id, placement.team_id))
    if row is None and placement.agent_group_name is not None:
        row = await session.scalar(select(OrgTeamPlacementRecord).where(
            col(OrgTeamPlacementRecord.organization_id) == org_id,
            col(OrgTeamPlacementRecord.agent_group_name) == placement.agent_group_name,
        ))
    if row is not None:
        identity = {"node_id", "source", "agent_group_name", "agent_group_version", "profile_id"}
        if row.model_dump(include=identity) != placement.model_dump(include=identity):
            raise ValueError(f"team placement conflicts with its existing reservation: {row.team_id}")
        if row.state == OrgTeamPlacementState.PENDING_DETACH:
            raise ValueError(f"team placement is pending detachment: {row.team_id}")
        return OrgTeamPlacement.model_validate(row)

    result = await session.execute(
        insert(OrgTeamPlacementRecord)
        .values(**placement.model_dump())
        .on_conflict_do_nothing(index_elements=["session_id", "team_id"])
    )
    if result.rowcount != 1:
        raise ValueError(f"team is already placed in another organization: {placement.team_id}")
    return placement


class OrgTeamPlacementStore:
    """Membership transitions for one shared organization."""

    def __init__(self, storage: PostgresOrgDbContext, organization_id: str, session_id: str | None) -> None:
        self.storage = storage
        self.organization_id = organization_id
        self.session_id = session_id

    async def get(self, team_id: str) -> OrgTeamPlacement | None:
        await self.storage.initialize()
        async with organization_session(self.storage, self.organization_id, self.session_id) as session:
            row = await session.get(OrgTeamPlacementRecord, (self.organization_id, team_id))
            return OrgTeamPlacement.model_validate(row) if row is not None else None

    async def get_for_package(self, name: str) -> OrgTeamPlacement | None:
        await self.storage.initialize()
        async with organization_session(self.storage, self.organization_id, self.session_id) as session:
            row = await session.scalar(select(OrgTeamPlacementRecord).where(
                col(OrgTeamPlacementRecord.organization_id) == self.organization_id,
                col(OrgTeamPlacementRecord.agent_group_name) == name,
            ))
            return OrgTeamPlacement.model_validate(row) if row is not None else None

    async def reserve(
        self,
        *,
        team_id: str,
        node_id: str,
        source: OrgTeamPlacementSource,
        agent_group_name: str | None = None,
        agent_group_version: str | None = None,
        profile_id: str | None = None,
    ) -> OrgTeamPlacement:
        """Reuse the existing reservation on a retry without transferring it."""
        if not self.session_id or not team_id.strip() or not node_id.strip():
            raise ValueError("session_id, team_id and node_id are required")
        if source == OrgTeamPlacementSource.PACKAGE:
            if not agent_group_name or not agent_group_name.strip():
                raise ValueError("agent_group_name is required for a package placement")
        elif agent_group_name is not None or agent_group_version is not None:
            raise ValueError("package fields require a package placement")
        if profile_id is not None and (source != OrgTeamPlacementSource.PROFILE or not profile_id.strip()):
            raise ValueError("profile_id requires a configured profile placement")
        await self.storage.initialize()
        record = OrgTeamPlacement(
            organization_id=self.organization_id,
            session_id=self.session_id,
            team_id=team_id,
            node_id=node_id,
            source=source,
            agent_group_name=agent_group_name,
            agent_group_version=agent_group_version,
            profile_id=profile_id,
        )
        async with organization_session(self.storage, self.organization_id, self.session_id, write=True) as session:
            organization = await session.get(OrgInfoRecord, self.organization_id)
            if json_loads(organization.metadata_json, {}).get(DISSOLVING):
                raise ValueError("organization membership is being detached")
            placement = await reserve_placement(session, record)
            await session.commit()
            return placement

    async def mark_ready(self, *, team_id: str, node_id: str) -> OrgTeamPlacement:
        await self.storage.initialize()
        async with organization_session(self.storage, self.organization_id, self.session_id, write=True) as session:
            row = await session.get(OrgTeamPlacementRecord, (self.organization_id, team_id))
            if row is None or row.node_id != node_id or row.state == OrgTeamPlacementState.PENDING_DETACH:
                raise ValueError(f"team placement cannot be marked ready on node {node_id}: {team_id}")
            leader = await session.scalar(select(col(OrgLeaderRecord.team_id)).where(
                col(OrgLeaderRecord.organization_id) == self.organization_id,
                col(OrgLeaderRecord.team_id) == team_id,
            ).limit(1))
            if leader is None:
                raise ValueError(f"team leader must be registered before confirming placement: {team_id}")
            row.state = OrgTeamPlacementState.READY
            await session.commit()
            return OrgTeamPlacement.model_validate(row)

    async def begin_detach(self, *, local_node_id: str | None = None) -> list[OrgTeamPlacement]:
        """Freeze membership, requiring remote acknowledgements before local teardown."""
        await self.storage.initialize()
        async with organization_cleanup_session(self.storage, self.organization_id, self.session_id) as session:
            if session is None:
                return []
            rows = (await session.scalars(select(OrgTeamPlacementRecord).where(
                col(OrgTeamPlacementRecord.organization_id) == self.organization_id,
            ))).all()
            if local_node_id is not None and any(row.node_id != local_node_id for row in rows):
                raise ValueError("organization still has remote teams awaiting detachment")
            organization = await session.get(OrgInfoRecord, self.organization_id)
            metadata = json_loads(organization.metadata_json, {})
            metadata[DISSOLVING] = True
            organization.metadata_json = json_dumps(metadata)
            for row in rows:
                row.state = OrgTeamPlacementState.PENDING_DETACH
            await session.execute(update(OrgTurnRoute).where(
                col(OrgTurnRoute.organization_id) == self.organization_id,
                col(OrgTurnRoute.session_id) == self.session_id,
                col(OrgTurnRoute.status).in_(("running", "waiting")),
            ).values(status="expired"))
            await session.commit()
            return [OrgTeamPlacement.model_validate(row) for row in rows]

    async def complete_detach(self, *, team_id: str, node_id: str) -> bool:
        """Remove the placement and leader rows after the owning node confirms cleanup."""
        await self.storage.initialize()
        async with organization_session(
            self.storage, self.organization_id, self.session_id, write=True, create=True,
        ) as session:
            row = await session.get(OrgTeamPlacementRecord, (self.organization_id, team_id))
            if row is None:
                return False
            if row.node_id != node_id or row.state != OrgTeamPlacementState.PENDING_DETACH:
                raise ValueError(f"team placement cannot be detached on node {node_id}: {team_id}")
            await session.execute(delete(OrgLeaderRecord).where(
                col(OrgLeaderRecord.organization_id) == self.organization_id,
                col(OrgLeaderRecord.team_id) == team_id,
            ))
            await session.delete(row)
            await session.commit()
            return True
