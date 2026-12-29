# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""DB-backed organization leader inbox (message service)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col

from openjiuwen.agent_teams.organization.db import (
    OrgStorage,
    PostgresOrgDbContext,
    json_dumps,
    json_loads,
    organization_cleanup_session,
    organization_session,
    resolve_org_storage,
)
from openjiuwen.agent_teams.organization.placements import filter_ready_leaders
from openjiuwen.agent_teams.organization.schema import (
    OrgLeaderMessageReceiptRecord,
    OrgLeaderMessageRecord,
    OrgLeaderRecord,
    OrgTaskRecord,
    OrgTaskStatus,
    OrgUnclaimedPhase,
)
from openjiuwen.agent_teams.organization.transport_api import TransportAPI, create_message_id
from openjiuwen.agent_teams.tools.database import TeamDatabase
from openjiuwen.agent_teams.tools.database.engine import get_current_time
from openjiuwen.core.common.logging import team_logger

logger = team_logger


@dataclass
class OrgMessageOpResult:
    ok: bool
    reason: str = ""
    data: dict[str, Any] | None = None


class OrgMessageService:
    """Persist and query leader-to-leader organization messages.

    Notification delivery stays with TransportAPI; this service owns durable
    message rows only.
    """

    def __init__(
        self,
        *,
        db: TeamDatabase | None = None,
        organization_id: str,
        session_id: str | None = None,
        messager: Any | None = None,
        db_context: OrgStorage | None = None,
    ) -> None:
        self.db = db
        self.organization_id = organization_id
        self.session_id = session_id
        self.messager = messager
        self.db_context = resolve_org_storage(db, db_context)

    async def initialize(self) -> None:
        await self.db_context.initialize()

    def _read(self):
        return organization_session(self.db_context, self.organization_id, self.session_id)

    def _write(self):
        return organization_session(self.db_context, self.organization_id, self.session_id, write=True)

    async def send_leader_message(
        self,
        *,
        from_team_id: str,
        from_leader_id: str,
        content: str,
        to_team_id: str | None = None,
        to_leader_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> OrgMessageOpResult:
        await self.initialize()
        message_id = create_message_id()
        now = get_current_time()
        async with self._write() as session:
            system_sender = from_team_id == from_leader_id == "__organization__"
            if isinstance(self.db_context, PostgresOrgDbContext) and not system_sender:
                sender = filter_ready_leaders(select(col(OrgLeaderRecord.team_id)).where(
                    col(OrgLeaderRecord.organization_id) == self.organization_id,
                    col(OrgLeaderRecord.team_id) == from_team_id,
                    col(OrgLeaderRecord.leader_id) == from_leader_id,
                ).limit(1), self.db_context, self.session_id)
                if await session.scalar(sender) is None:
                    return OrgMessageOpResult(ok=False, reason="sender is not a ready organization leader")
            recipient_leaders = await self._resolve_recipients(
                session,
                from_team_id=from_team_id,
                to_team_id=to_team_id,
                to_leader_id=to_leader_id,
            )
            if not recipient_leaders:
                target = str(to_team_id or "").strip()
                if target:
                    return OrgMessageOpResult(
                        ok=False,
                        reason=(
                            f"org_send_leader_message target is not an organization member team: {target}. "
                            "Use this Team's send_message for in-team teammates; "
                            "org_send_leader_message only targets other organization teams "
                            "(org team_id), never member names."
                        ),
                    )
                logger.warning(
                    "leader message has no delivery targets: org=%s from=%s to=%s",
                    self.organization_id,
                    from_team_id,
                    to_team_id,
                )
                return OrgMessageOpResult(ok=False, reason="no delivery targets for leader message")
            row = OrgLeaderMessageRecord(
                message_id=message_id,
                organization_id=self.organization_id,
                from_team_id=from_team_id,
                from_leader_id=from_leader_id,
                to_team_id=to_team_id,
                to_leader_id=to_leader_id,
                content=content,
                created_at=now,
                metadata_json=json_dumps(metadata or {}),
            )
            session.add(row)
            for recipient_team_id, recipient_leader_id in recipient_leaders:
                session.add(
                    OrgLeaderMessageReceiptRecord(
                        message_id=message_id,
                        recipient_team_id=recipient_team_id,
                        organization_id=self.organization_id,
                        recipient_leader_id=recipient_leader_id,
                        created_at=now,
                    )
                )
            await session.commit()
        data = self._message_dict(row)
        delivered: list[str] = []
        failed: list[str] = []
        if self.messager is not None and self.session_id:
            transport = TransportAPI(
                organization_id=self.organization_id,
                session_id=self.session_id,
                from_team_id=from_team_id,
                messager=self.messager,
            )
            for recipient_team_id, _ in recipient_leaders:
                result = await transport.deliver(
                    content,
                    recipient_team_id,
                    message_id=message_id,
                )
                if not result.success:
                    logger.warning(
                        "leader message delivery failed: message=%s to=%s reason=%s",
                        message_id,
                        recipient_team_id,
                        result.reason,
                    )
                    failed.append(recipient_team_id)
                    continue
                delivered.append(recipient_team_id)
        elif self.messager is None:
            logger.warning(
                "leader message persisted but not delivered: message=%s org=%s (messager is None)",
                message_id,
                self.organization_id,
            )
        elif not self.session_id:
            logger.warning(
                "leader message persisted but not delivered: message=%s org=%s (session_id is empty)",
                message_id,
                self.organization_id,
            )
        data["delivered_to"] = delivered
        if failed:
            data["failed_to"] = failed
            return OrgMessageOpResult(
                ok=False, data=data,
                reason=f"Message {message_id} was saved but notification failed for: {', '.join(failed)}",
            )
        return OrgMessageOpResult(ok=True, data=data)

    async def list_leader_messages(
        self,
        *,
        team_id: str,
        include_broadcast: bool = True,
        unread_only: bool = False,
        limit: int = 50,
        offset: int = 0,
        after_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """List receipts in display order, or scan by ascending ID with ``after_id``."""
        await self.initialize()
        stmt = (
            select(OrgLeaderMessageRecord, OrgLeaderMessageReceiptRecord)
            .join(
                OrgLeaderMessageReceiptRecord,
                col(OrgLeaderMessageReceiptRecord.message_id) == col(OrgLeaderMessageRecord.message_id),
            )
            .where(
                col(OrgLeaderMessageRecord.organization_id) == self.organization_id,
                col(OrgLeaderMessageReceiptRecord.organization_id) == self.organization_id,
                col(OrgLeaderMessageReceiptRecord.recipient_team_id) == team_id,
            )
        )
        if not include_broadcast:
            stmt = stmt.where(col(OrgLeaderMessageRecord.to_team_id) == team_id)
        if unread_only:
            stmt = stmt.where(col(OrgLeaderMessageReceiptRecord.handled_at).is_(None))
        if after_id is not None:
            stmt = stmt.where(col(OrgLeaderMessageRecord.message_id) > after_id).order_by(
                col(OrgLeaderMessageRecord.message_id)
            )
        else:
            stmt = stmt.order_by(
                col(OrgLeaderMessageRecord.created_at).desc(),
                col(OrgLeaderMessageRecord.message_id).desc(),
            ).offset(offset)
        async with self._read() as session:
            rows = (await session.execute(stmt.limit(limit))).all()
            return [self._message_dict(message, receipt) for message, receipt in rows]

    async def get_leader_message(self, *, message_id: str, team_id: str) -> dict[str, Any] | None:
        await self.initialize()
        stmt = (
            select(OrgLeaderMessageRecord, OrgLeaderMessageReceiptRecord)
            .join(
                OrgLeaderMessageReceiptRecord,
                col(OrgLeaderMessageReceiptRecord.message_id) == col(OrgLeaderMessageRecord.message_id),
            )
            .where(
                col(OrgLeaderMessageRecord.message_id) == message_id,
                col(OrgLeaderMessageRecord.organization_id) == self.organization_id,
                col(OrgLeaderMessageReceiptRecord.recipient_team_id) == team_id,
            )
        )
        async with self._read() as session:
            row = (await session.execute(stmt)).one_or_none()
            return self._message_dict(*row) if row else None

    @staticmethod
    def add_system_notification(
        session: Any,
        *,
        organization_id: str,
        message_id: str,
        team_id: str,
        leader_id: str | None,
        content: str,
        metadata: dict[str, Any],
        now: int,
    ) -> None:
        """Stage a notification in the caller's task-state transaction."""

        session.add(
            OrgLeaderMessageRecord(
                message_id=message_id,
                organization_id=organization_id,
                from_team_id="__organization__",
                from_leader_id="__organization__",
                to_team_id=team_id,
                to_leader_id=leader_id,
                content=content,
                metadata_json=json_dumps(metadata),
                created_at=now,
            )
        )
        session.add(
            OrgLeaderMessageReceiptRecord(
                message_id=message_id,
                recipient_team_id=team_id,
                recipient_leader_id=leader_id,
                organization_id=organization_id,
                created_at=now,
            )
        )

    async def list_pending_system_notifications(self, *, after_id: str = "", limit: int = 100) -> list[dict[str, Any]]:
        """Keyset pagination keeps handled messages from shifting subsequent pages."""

        await self.initialize()
        stmt = (
            select(OrgLeaderMessageRecord, OrgLeaderMessageReceiptRecord)
            .join(
                OrgLeaderMessageReceiptRecord,
                col(OrgLeaderMessageReceiptRecord.message_id) == col(OrgLeaderMessageRecord.message_id),
            )
            .where(
                col(OrgLeaderMessageRecord.organization_id) == self.organization_id,
                col(OrgLeaderMessageRecord.from_team_id) == "__organization__",
                col(OrgLeaderMessageReceiptRecord.handled_at).is_(None),
                col(OrgLeaderMessageRecord.message_id) > after_id,
            )
            .order_by(col(OrgLeaderMessageRecord.message_id))
            .limit(limit)
        )
        async with self._read() as session:
            return [self._message_dict(*row) for row in (await session.execute(stmt)).all()]

    async def ack_leader_message(
        self,
        *,
        message_id: str,
        team_id: str,
        leader_id: str,
        handling_result: str | None = None,
    ) -> OrgMessageOpResult:
        await self.initialize()
        key = (message_id, team_id)
        async with self._write() as session:
            receipt = await session.get(OrgLeaderMessageReceiptRecord, key)
            if receipt is None or receipt.organization_id != self.organization_id:
                return OrgMessageOpResult(ok=False, reason="leader message not found")
            already_handled = receipt.handled_at is not None
            if not already_handled:
                now = get_current_time()
                message = await session.get(OrgLeaderMessageRecord, message_id)
                if message is not None and message.from_team_id == "__organization__":
                    metadata = json_loads(message.metadata_json, {})
                    task_id = metadata.get("task_id")
                    task = await session.get(OrgTaskRecord, task_id) if task_id else None
                    if self._requires_description_revision(metadata, task, now):
                        logger.warning(
                            "ack_leader_message blocked: revision required before ack (message=%s task=%s)",
                            message_id,
                            metadata.get("task_id"),
                        )
                        return OrgMessageOpResult(ok=False, reason="supplement the description before acknowledging")
                receipt.recipient_leader_id = leader_id
                receipt.handled_at = now
                receipt.handling_result_json = json_dumps(handling_result)
                await session.commit()
            data = self._receipt_dict(receipt)
            data["already_handled"] = already_handled
            return OrgMessageOpResult(ok=True, data=data)

    @staticmethod
    def _requires_description_revision(metadata: dict[str, Any], task: OrgTaskRecord | None, now: int) -> bool:
        """A live revision request may only be acknowledged after a successful revision."""

        if metadata.get("unclaimed_kind") != "revision" or task is None:
            return False
        return (
            task.status == OrgTaskStatus.OPEN.value
            and task.unclaimed_phase == OrgUnclaimedPhase.REVISION_PENDING.value
            and task.unclaimed_deadline_at > now
        )

    async def purge_organization(self, *, db_session: AsyncSession | None = None) -> int:
        """Delete every leader message owned by this organization."""

        if db_session is None:
            await self.initialize()
        async with organization_cleanup_session(
            self.db_context, self.organization_id, self.session_id, db_session=db_session
        ) as session:
            if session is None:
                return 0
            await session.execute(
                delete(OrgLeaderMessageReceiptRecord).where(
                    col(OrgLeaderMessageReceiptRecord.organization_id) == self.organization_id
                )
            )
            result = await session.execute(
                delete(OrgLeaderMessageRecord).where(
                    col(OrgLeaderMessageRecord.organization_id) == self.organization_id
                )
            )
            if db_session is None:
                await session.commit()
            return max(result.rowcount or 0, 0)

    async def _resolve_recipients(
        self,
        session: AsyncSession,
        *,
        from_team_id: str,
        to_team_id: str | None,
        to_leader_id: str | None,
    ) -> list[tuple[str, str | None]]:
        stmt = select(OrgLeaderRecord).where(col(OrgLeaderRecord.organization_id) == self.organization_id)
        if to_team_id:
            stmt = stmt.where(col(OrgLeaderRecord.team_id) == to_team_id)
        else:
            stmt = stmt.where(col(OrgLeaderRecord.team_id) != from_team_id)
        stmt = filter_ready_leaders(stmt, self.db_context, self.session_id)
        leaders = (await session.execute(stmt)).scalars().all()
        if to_leader_id:
            leaders = [leader for leader in leaders if leader.leader_id == to_leader_id]
        recipients = {leader.team_id: leader.leader_id for leader in leaders}
        return sorted(recipients.items())

    @classmethod
    def _message_dict(
        cls,
        row: OrgLeaderMessageRecord,
        receipt: OrgLeaderMessageReceiptRecord | None = None,
    ) -> dict[str, Any]:
        data = {
            "message_id": row.message_id,
            "organization_id": row.organization_id,
            "from_team_id": row.from_team_id,
            "from_leader_id": row.from_leader_id,
            "to_team_id": row.to_team_id,
            "to_leader_id": row.to_leader_id,
            "content": row.content,
            "created_at": row.created_at,
            "metadata": json_loads(row.metadata_json, {}),
        }
        if receipt is not None:
            data.update(cls._receipt_dict(receipt))
        return data

    @staticmethod
    def _receipt_dict(receipt: OrgLeaderMessageReceiptRecord) -> dict[str, Any]:
        return {
            "recipient_team_id": receipt.recipient_team_id,
            "recipient_leader_id": receipt.recipient_leader_id,
            "handled_at": receipt.handled_at,
            "handling_result": json_loads(receipt.handling_result_json, None),
        }


__all__ = ["OrgMessageOpResult", "OrgMessageService"]
