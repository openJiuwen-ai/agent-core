# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""High-level process-local team organization manager."""

from __future__ import annotations

from typing import Any, Awaitable, Callable

from openjiuwen.agent_teams.messager import Messager
from openjiuwen.agent_teams.organization.db import (
    OrgStorage,
    PostgresOrgDbContext,
    organization_cleanup_session,
    resolve_org_storage,
)
from openjiuwen.agent_teams.organization.events import BaseOrgEvent, OrgTopic
from openjiuwen.agent_teams.organization.message_service import OrgMessageService
from openjiuwen.agent_teams.organization.placements import OrgTeamPlacementStore
from openjiuwen.agent_teams.organization.schema import OrganizationSpec, OrgLeaderHandle, OrgUnclaimedTaskPolicy
from openjiuwen.agent_teams.organization.task_pool import OrgTaskManager
from openjiuwen.agent_teams.tools.database import TeamDatabase


class TeamOrganizationManager:
    """Owns one organization's DB-backed task pool and message service."""

    def __init__(
        self,
        *,
        organization_id: str,
        db: TeamDatabase | None = None,
        messager: Messager | None = None,
        session_id: str | None = None,
        db_context: OrgStorage | None = None,
    ) -> None:
        self.organization_id = organization_id
        self.messager = messager
        self.session_id = session_id
        self.db_context = resolve_org_storage(db, db_context)
        self.placements = (
            OrgTeamPlacementStore(self.db_context, organization_id, session_id)
            if isinstance(self.db_context, PostgresOrgDbContext) else None
        )
        self.task_pool = OrgTaskManager(
            db=db,
            organization_id=organization_id,
            messager=messager,
            session_id=session_id,
            db_context=self.db_context,
        )
        self.message_service = OrgMessageService(
            db=db,
            organization_id=organization_id,
            session_id=session_id,
            messager=messager,
            db_context=self.db_context,
        )

    async def initialize(
        self,
        *,
        display_name: str | None = None,
        description: str | None = None,
        metadata: dict[str, Any] | None = None,
        unclaimed_task_policy: OrgUnclaimedTaskPolicy | None = None,
        owner_node_id: str | None = None,
    ) -> OrganizationSpec:
        return await self.task_pool.ensure_organization(
            owner_node_id=owner_node_id,
            display_name=display_name,
            description=description,
            metadata=metadata,
            unclaimed_task_policy=unclaimed_task_policy,
        )

    async def register_leader(
        self,
        *,
        team_id: str,
        leader_id: str,
        leader_member_name: str | None = None,
        capabilities: list[str] | None = None,
    ) -> OrgLeaderHandle:
        return await self.task_pool.register_leader(
            team_id=team_id,
            leader_id=leader_id,
            leader_member_name=leader_member_name,
            capabilities=capabilities,
        )

    async def get_organization(self) -> OrganizationSpec | None:
        """Return organization metadata together with its current leaders."""

        return await self.task_pool.get_organization()

    async def dissolve_organization(self) -> dict[str, int]:
        """Atomically erase inbox, task-pool and membership state."""

        await self.db_context.initialize()
        async with organization_cleanup_session(self.db_context, self.organization_id, self.session_id) as session:
            if session is None:
                return {"leader_messages": 0, **self.task_pool.empty_deletion_counts()}
            deleted = {"leader_messages": await self.message_service.purge_organization(db_session=session)}
            deleted.update(await self.task_pool.dissolve_organization(db_session=session))
            await session.commit()
        return deleted

    def set_messager(self, messager: Messager) -> None:
        """Attach the session's transport without replacing services already held by callers."""
        self.messager = messager
        self.task_pool.messager = messager
        self.message_service.messager = messager

    async def publish_event(self, event: BaseOrgEvent, *, team_inbox_id: str | None = None) -> None:
        """Publish a small organization event after durable state is updated."""

        await self.task_pool.publish_event(event, team_inbox_id=team_inbox_id)

    async def subscribe(
        self,
        *,
        topic: OrgTopic,
        handler: Callable[[Any], Awaitable[None]],
        team_id: str | None = None,
    ) -> str:
        """Subscribe to an organization topic and return the concrete topic id."""

        if self.messager is None:
            raise RuntimeError("Organization manager has no messager")
        if not self.session_id:
            raise RuntimeError("Organization manager has no session_id")
        topic_id = topic.build(self.session_id, self.organization_id, team_id)
        await self.messager.subscribe(topic_id, handler)
        return topic_id

    async def unsubscribe(self, *, topic: OrgTopic, team_id: str | None = None) -> str:
        """Unsubscribe from an organization topic and return the concrete topic id."""

        if self.messager is None:
            raise RuntimeError("Organization manager has no messager")
        if not self.session_id:
            raise RuntimeError("Organization manager has no session_id")
        topic_id = topic.build(self.session_id, self.organization_id, team_id)
        await self.messager.unsubscribe(topic_id)
        return topic_id


__all__ = ["TeamOrganizationManager"]
