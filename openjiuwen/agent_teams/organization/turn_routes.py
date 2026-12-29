# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared routing of organization turns; never stores prompts, answers or credentials."""

from contextlib import asynccontextmanager

from sqlalchemy import Select, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import col

from openjiuwen.agent_teams.organization.db import PostgresOrgDbContext, organization_session
from openjiuwen.agent_teams.organization.schema import (
    OrgInfoRecord,
    OrgTeamPlacementRecord,
    OrgTeamPlacementState,
    OrgTurnRoute as Route,
)


class OrgTurnRoutes:
    """Route turns to ready teams. Only node restart cleanup spans organizations."""

    def __init__(self, storage: PostgresOrgDbContext):
        self.storage = storage

    @asynccontextmanager
    async def _write(self, route: Route):
        await self.storage.initialize()
        async with organization_session(
            self.storage, route.organization_id, route.session_id, write=True,
        ) as db:
            # Placement changes take the same organization lock as turn writes.
            team = await db.get(OrgTeamPlacementRecord, (route.organization_id, route.team_id))
            if team is None or (team.session_id, team.node_id, team.state) != (
                route.session_id, route.node_id, OrgTeamPlacementState.READY,
            ):
                raise ValueError("expired organization turn: team is not ready on this node")
            yield db
            await db.commit()

    async def start(self, route: Route) -> None:
        async with self._write(route) as db:
            statement = insert(Route).values(**route.model_dump()).on_conflict_do_nothing()
            result = await db.execute(statement.returning(col(Route.turn_request_id)))
            if result.scalar_one_or_none() is None:
                raise ValueError("duplicate organization turn")

    async def _read_active(self, session_id: str, organization_id: str | None, query: Select) -> list[Route]:
        sessions = await self.storage.initialize()
        if organization_id is None:
            # A Gateway restoring a session may not yet have a team or organization ID.
            async with sessions.read() as db:
                ids = (await db.scalars(select(col(OrgInfoRecord.organization_id)).where(
                    col(OrgInfoRecord.session_id) == session_id,
                ).limit(2))).all()
            if not ids:
                return []
            if len(ids) > 1:
                raise ValueError("organization_id is required for a session with multiple organizations")
            organization_id = ids[0]
        # Ignore orphaned routes left by older workers, including routes on a former node.
        placement = OrgTeamPlacementRecord
        ready = select(placement).where(
            col(placement.session_id) == session_id, col(placement.organization_id) == organization_id,
            col(placement.team_id) == col(Route.team_id), col(placement.node_id) == col(Route.node_id),
            col(placement.state) == OrgTeamPlacementState.READY,
        )
        query = query.where(
            col(Route.session_id) == session_id, col(Route.organization_id) == organization_id,
            col(Route.status).in_(("running", "waiting")), ready.exists(),
        )
        async with organization_session(self.storage, organization_id, session_id) as db:
            rows = list((await db.scalars(query)).all())
            for row in rows:
                db.expunge(row)
            return rows

    async def active(self, session_id: str, *, organization_id: str | None = None) -> list[Route]:
        """Return running and waiting turns for restoring the team's activity after refresh."""
        return await self._read_active(session_id, organization_id, select(Route))

    async def find(
        self, session_id: str, *, organization_id: str | None = None, team_id: str = "",
        turn_request_id: str = "", interaction_id: str = "",
    ) -> Route | None:
        """Missing targets never select an arbitrary turn, even with just one active team."""
        if not session_id or not (team_id or turn_request_id or interaction_id):
            raise ValueError("missing organization turn identity")
        query = select(Route)
        if team_id:
            query = query.where(col(Route.team_id) == team_id)
        if turn_request_id:
            query = query.where(col(Route.turn_request_id) == turn_request_id)
        if interaction_id:
            query = query.where(col(Route.interaction_id) == interaction_id, col(Route.status) == "waiting")
        matches = await self._read_active(session_id, organization_id, query.limit(2))
        if len(matches) > 1:
            raise ValueError("ambiguous organization turn")
        return next(iter(matches), None)

    @staticmethod
    def _target(route: Route):
        return update(Route).where(
            col(Route.session_id) == route.session_id, col(Route.organization_id) == route.organization_id,
            col(Route.team_id) == route.team_id, col(Route.node_id) == route.node_id,
            col(Route.turn_request_id) == route.turn_request_id, col(Route.source) == route.source,
        )

    async def _change(self, route: Route, statement) -> None:
        async with self._write(route) as db:
            result = await db.execute(statement.returning(col(Route.turn_request_id)))
            if result.scalar_one_or_none() is None:
                raise ValueError("expired organization turn")

    async def question(self, route: Route, interaction_id: str, interrupt_id: str, sequence: int) -> None:
        """Record a question using the Gateway's one-based event sequence."""
        if not interaction_id:
            raise ValueError("missing interaction id")
        if sequence < 1:
            raise ValueError("organization question sequence must start at 1")
        await self._change(route, self._target(route).where(
            col(Route.status) == "running", col(Route.sequence) < sequence,
        ).values(status="waiting", interaction_id=interaction_id, interrupt_id=interrupt_id, sequence=sequence))

    async def resume(self, route: Route, interaction_id: str, interrupt_id: str) -> None:
        await self._change(route, self._target(route).where(
            col(Route.status) == "waiting", col(Route.sequence) == route.sequence,
            col(Route.interaction_id) == interaction_id, col(Route.interrupt_id) == interrupt_id,
        ).values(status="running", interaction_id="", interrupt_id=""))

    async def finish(self, route: Route, *, cancelled: bool = False) -> None:
        await self._change(route, self._target(route).where(
            col(Route.status).in_(("running", "waiting")),
        ).values(status="cancelled" if cancelled else "completed"))

    @asynccontextmanager
    async def history(self, route: Route, sequence: int):
        """Owner advances the cursor only after a successful, ordered history write."""
        async with self._write(route) as db:
            result = await db.execute(self._target(route).where(
                col(Route.status) != "expired",
                col(Route.history_sequence) < sequence,
            ).values(history_sequence=sequence).returning(col(Route.turn_request_id)))
            yield result.scalar_one_or_none() is not None

    async def expire_node(self, node_id: str) -> None:
        """A fresh execution process cannot resume its predecessor's coroutines."""
        sessions = await self.storage.initialize()
        async with sessions.write() as db:
            await db.execute(update(Route).where(
                col(Route.node_id) == node_id, col(Route.status).in_(("running", "waiting")),
            ).values(status="expired"))
            await db.commit()
