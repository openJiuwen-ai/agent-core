# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Message and message-read-status data access object."""

import asyncio
import json
from typing import TYPE_CHECKING, Iterable, List, Optional

from sqlalchemy import JSON, cast, select, type_coerce, update, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

if TYPE_CHECKING:
    from openjiuwen.agent_teams.team_workspace.session_file_store import SessionFileStore

from openjiuwen.agent_teams.schema.status import MemberStatus
from openjiuwen.agent_teams.tools.database.engine import (
    DbSessions,
    get_current_time,
    retry_on_locked,
    retry_on_transient,
)
from openjiuwen.agent_teams.tools.models import (
    TeamMember,
    TeamMessageBase,
    _get_group_notification_model,
    _get_message_model,
    _get_message_read_status_model,
)
from openjiuwen.core.common.logging import team_logger

# Recipients whose unread rows never count as outstanding team work: a
# SHUTDOWN member will not read again, a DORMANT member reads on wake.
_UNREAD_EXEMPT_STATUSES: tuple[str, ...] = (MemberStatus.SHUTDOWN.value, MemberStatus.DORMANT.value)


class MessageDao:
    """Data access object for message and message-read-status tables."""

    def __init__(
        self,
        sessions: DbSessions,
        *,
        file_store: Optional["SessionFileStore"] = None,
    ) -> None:
        """Initialize message DAO with the shared read/write session provider.

        Args:
            file_store: Optional content store. When set, message
                bodies are written to session files (DB keeps the ``#file#``
                placeholder; the path is derived from the row) and
                dereferenced on read; when ``None`` (default) behaviour is
                unchanged (inline ``content``).
        """
        self._sessions = sessions
        self._file_store = file_store

    @staticmethod
    def _session_id() -> Optional[str]:
        from openjiuwen.agent_teams.context import get_session_id

        return get_session_id()

    def _to_stored(self, team_name: str, content: str, *, object_id: str, kind: str, to_member: Optional[str]) -> str:
        """Persist ``content`` to a session file; return the ``#file#`` placeholder.

        On IO failure the raw text is returned instead, so the caller stores
        it inline — the non-placeholder value keeps the degradation visible
        (and read-back correct) without any path stored in the DB. Empty
        content (templated messages, UC-B6) stays inline — ``""`` is not a
        placeholder, so no file is created and no read is triggered.

        Message files cannot be overwritten. A conflicting file (including an
        orphan from a rolled-back insert) falls back inline; the database still
        decides which message ID is accepted without changing an existing body.
        """
        if not content:
            return content
        if self._file_store is None:
            return content
        session_id = self._session_id()
        if not session_id:
            return content
        from openjiuwen.agent_teams.team_workspace.session_file_store import CONTENT_IN_FILE, FileAddress

        try:
            self._file_store.put(
                content,
                FileAddress(
                    team_name=team_name,
                    session_id=session_id,
                    kind=kind,
                    object_id=object_id,
                    to_member=to_member,
                ),
            )
            return CONTENT_IN_FILE
        except (OSError, ValueError) as exc:
            team_logger.warning("content spill failed for %s; keeping inline: %s", object_id, exc)
            return content

    @staticmethod
    def _is_placeholder(content: str) -> bool:
        """True when ``content`` marks a body stored in a session file.

        Imported lazily — a module-level import of the team_workspace
        package from the DAO layer triggers a circular import chain.
        """
        from openjiuwen.agent_teams.team_workspace.session_file_store import CONTENT_IN_FILE

        return content == CONTENT_IN_FILE

    def _deref_row(self, row: TeamMessageBase) -> str:
        """Read a placeholder row's body from its session file.

        The file path is derived from the row's own fields (kind by
        ``broadcast``, object id = ``message_id``, to-member), so the DB
        never stores a pointer. Any resolution/IO failure degrades back to
        the stored value (the placeholder) instead of raising.
        """
        session_id = self._session_id()
        if not session_id:
            return row.content
        from openjiuwen.agent_teams.team_workspace.session_file_store import (
            KIND_BROADCAST,
            KIND_DIRECT,
            FileAddress,
        )

        try:
            return self._file_store.get(
                FileAddress(
                    team_name=row.team_name,
                    session_id=session_id,
                    kind=KIND_BROADCAST if row.broadcast else KIND_DIRECT,
                    object_id=row.message_id,
                    to_member=row.to_member_name,
                )
            )
        except (ValueError, OSError) as exc:
            team_logger.warning("content deref failed for %s: %s", row.message_id, exc)
            return row.content

    def _hydrate_row(self, row: Optional[TeamMessageBase]) -> Optional[TeamMessageBase]:
        """Dereference a message row's ``content`` in place."""
        if row is not None and self._is_placeholder(row.content):
            row.content = self._deref_row(row)
        return row

    def _hydrate_rows(self, rows: List[TeamMessageBase]) -> List[TeamMessageBase]:
        for row in rows:
            if self._is_placeholder(row.content):
                row.content = self._deref_row(row)
        return rows

    async def _hydrate_row_off_loop(self, row: Optional[TeamMessageBase]) -> Optional[TeamMessageBase]:
        """``_hydrate_row`` on a worker thread, after the read session closed.

        Dereferencing is synchronous file IO; doing it inside ``read()`` held
        a pooled reader connection and blocked the event loop that every
        in-process team member shares. ``to_thread`` copies the context, so
        the bound session id still resolves the file path.
        """
        if row is None or not self._is_placeholder(row.content):
            return row
        return await asyncio.to_thread(self._hydrate_row, row)

    async def _hydrate_rows_off_loop(self, rows: Iterable[TeamMessageBase]) -> List[TeamMessageBase]:
        """``_hydrate_rows`` on a worker thread; see ``_hydrate_row_off_loop``."""
        rows = list(rows)
        if not any(self._is_placeholder(row.content) for row in rows):
            return rows
        return await asyncio.to_thread(self._hydrate_rows, rows)

    async def get_message_identity(
        self, message_id: str, *, session_id: str | None = None,
    ) -> tuple[str, str] | None:
        """Read a message's team and sender without hydrating text or changing read state."""
        model = _get_message_model(session_id)
        async with self._sessions.read() as session:
            row = (await session.execute(select(model.team_name, model.from_member_name).where(
                model.message_id == message_id,
            ))).one_or_none()
            return (row.team_name, row.from_member_name) if row is not None else None

    async def get_message(self, message_id: str) -> Optional[TeamMessageBase]:
        """Get message information by ID."""
        message_model = _get_message_model()
        async with self._sessions.read() as session:
            result = await session.execute(select(message_model).where(message_model.message_id == message_id))
            row = result.scalar_one_or_none()
        return await self._hydrate_row_off_loop(row)

    async def get_delivery_states(self, team_name: str, message_ids: list[str]) -> list[dict]:
        """Read at most 100 IDs without bodies or read-state changes.

        ``is_read`` is returned only for private messages. Broadcast consumption
        is per recipient in ``meta.delivery_feedback[member].handled``; missing
        feedback is unknown, not an unread receipt.
        """
        if len(message_ids) > 100:
            raise ValueError("Delivery state queries accept at most 100 message IDs")
        model = _get_message_model()
        async with self._sessions.read() as session:
            result = await session.execute(select(
                model.message_id, model.to_member_name, model.broadcast, model.is_read, model.meta,
            ).where(model.team_name == team_name, model.message_id.in_(message_ids)))
            states = [dict(row) for row in result.mappings()]
            for state in states:
                if state["broadcast"]:
                    state.pop("is_read", None)
            return states

    @staticmethod
    def _receiver_routed_clause(session, message_model):
        # SQLite JSON operators consume the text directly; its CAST AS JSON
        # produces a number. Other supported dialects need a JSON cast.
        meta = (type_coerce(message_model.meta, JSON) if session.bind.dialect.name == "sqlite"
                else cast(message_model.meta, JSON))
        return meta["receiver_routed"].as_boolean().is_(True)

    @staticmethod
    def _feedback_unread(meta, member_name):
        data = json.loads(meta) if isinstance(meta, str) and meta else (meta or {})
        if not data.get("receiver_routed") or "delivery_feedback" not in data:
            return None
        entry = data["delivery_feedback"].get(member_name)
        # Keep historical withdrawn receipts terminal; no recall tool is exposed.
        return not (entry or {}).get("handled", False) and (entry or {}).get("state") not in {
            "submitted", "dropped", "withdrawn", "stopped", "cleared", "held", "merged",
        }

    async def save_delivery_mode(self, message_id: str, member_name: str, mode: str, target_tasks: dict) -> None:
        """Remember the receiver decision; read state stays in mark_read."""
        async with self._sessions.write() as session:
            model = _get_message_model()
            row = (await session.execute(select(model).where(
                model.message_id == message_id).with_for_update())).scalar_one_or_none()
            if row is not None:
                meta = json.loads(row.meta)
                entry = meta.setdefault("delivery_feedback", {}).setdefault(member_name, {})
                entry.update(mode=mode, target_tasks=target_tasks)
                row.meta = json.dumps(meta, ensure_ascii=False)
                await session.commit()

    async def create_message(
        self,
        message_id: str,
        team_name: str,
        from_member_name: str,
        content: str,
        *,
        to_member_name: Optional[str] = None,
        broadcast: bool = False,
        is_read: bool = False,
        protocol: str = "plain",
        meta: Optional[dict] = None,
        inline_content: bool = False,
    ) -> bool:
        """Create a new team message.

        Args:
            is_read: Initial read flag for direct messages. Used to mark
                messages addressed to members with no live consumer (e.g.
                the HITT human_agent) as already read so mailbox polling
                does not keep re-firing on them. Ignored for broadcasts,
                whose per-member read state lives in MessageReadStatus.
            protocol: Message format — ``"plain"`` for normal text,
                ``"json"`` for structured payloads (e.g. approval results).
            meta: Framework-only delivery payload, JSON-serialized into the
                ``meta`` column. A templated message carries the template key
                plus its refs/params here and stores an empty ``content`` —
                the delivery path expands it. See ``message_template.py``.
        """
        message_model = _get_message_model()

        from openjiuwen.agent_teams.team_workspace.session_file_store import (
            KIND_BROADCAST,
            KIND_DIRECT,
        )

        stored_content = content if inline_content else self._to_stored(
            team_name,
            content,
            object_id=message_id,
            kind=KIND_BROADCAST if broadcast else KIND_DIRECT,
            to_member=to_member_name,
        )

        async def _op() -> bool:
            try:
                async with self._sessions.write() as session:
                    latest = (await session.execute(select(func.max(message_model.timestamp)).where(
                        message_model.team_name == team_name,
                    ))).scalar_one_or_none() or 0
                    message = message_model(
                        message_id=message_id,
                        team_name=team_name,
                        from_member_name=from_member_name,
                        to_member_name=to_member_name,
                        content=stored_content,
                        timestamp=max(get_current_time(), latest + 1),
                        broadcast=broadcast,
                        protocol=protocol,
                        meta=json.dumps(meta, ensure_ascii=False) if meta else None,
                        is_read=None if broadcast else is_read,
                    )
                    session.add(message)
                    await session.commit()
                team_logger.info("Message %s created", message_id)
                return True
            except IntegrityError as e:
                team_logger.error("Failed to create %s, reason is %s", message_id, e)
                return False

        return await retry_on_locked(_op, on_locked_result=False, label=f"create_message {message_id}")

    async def create_direct_messages(
        self,
        *,
        team_name: str,
        from_member_name: str,
        content: str,
        recipients: List[tuple[str, str]],
        protocol: str = "plain",
        meta: dict | None = None,
    ) -> int:
        """Insert N point-to-point messages (same content) in ONE transaction.

        Batch counterpart to ``create_message`` for multicast: one write-lock
        acquisition + one COMMIT (one fsync) covers every recipient, instead
        of N separate transactions each paying their own fsync — the dominant
        multicast write-tail cost under the process-wide write lock. The whole
        batch is atomic: an ``IntegrityError`` rolls back all rows and returns
        0. ``is_read`` starts False (multicast never targets consumer-less
        pseudo-members — the tool layer rejects ``user`` and ``*``).

        Args:
            team_name: Team the messages belong to.
            from_member_name: Sender member id.
            content: Shared message body.
            recipients: ``(message_id, to_member_name)`` pairs, in delivery
                order. Message ids are minted by the caller (mirrors
                ``create_message``).
            protocol: Message format (``"plain"`` / ``"json"``).

        Returns:
            Number of rows inserted; 0 when ``recipients`` is empty or the
            batch failed (nothing committed).
        """
        if not recipients:
            return 0
        message_model = _get_message_model()
        now = get_current_time()

        # Multicast: one session file per row. Every row
        # must be able to derive its own file path from its own fields
        # (``message_id`` + ``to_member_name``), so there is no shared file
        # or shared pointer — the same content is written N times and the DB
        # keeps the ``#file#`` placeholder on every row. All spills happen
        # *before* the write transaction: synchronous file IO must not hold
        # the process-wide SQLite write lock (matches ``create_message``).
        from openjiuwen.agent_teams.team_workspace.session_file_store import KIND_DIRECT

        stored_contents = [
            self._to_stored(
                team_name,
                content,
                object_id=message_id,
                kind=KIND_DIRECT,
                to_member=to_member_name,
            )
            for message_id, to_member_name in recipients
        ]

        async def _op() -> int:
            try:
                async with self._sessions.write() as session:
                    latest = (await session.execute(select(func.max(message_model.timestamp)).where(
                        message_model.team_name == team_name,
                    ))).scalar_one_or_none() or 0
                    timestamp = max(now, latest + 1)
                    for (message_id, to_member_name), stored_content in zip(recipients, stored_contents):
                        session.add(
                            message_model(
                                message_id=message_id,
                                team_name=team_name,
                                from_member_name=from_member_name,
                                to_member_name=to_member_name,
                                content=stored_content,
                                timestamp=timestamp,
                                broadcast=False,
                                protocol=protocol,
                                meta=json.dumps(meta, ensure_ascii=False) if meta else None,
                                is_read=False,
                            )
                        )
                    await session.commit()
                team_logger.info("Created %d direct messages from %s", len(recipients), from_member_name)
                return len(recipients)
            except IntegrityError as e:
                team_logger.error(
                    "Failed to batch-create %d messages from %s: %s",
                    len(recipients),
                    from_member_name,
                    e,
                )
                return 0

        return await retry_on_locked(_op, on_locked_result=0, label=f"create_direct_messages ({len(recipients)})")

    async def get_messages(
        self,
        team_name: str,
        to_member_name: str,
        unread_only: bool = False,
        from_member_name: Optional[str] = None,
    ) -> List[TeamMessageBase]:
        """Get direct (point-to-point) messages for a specific member."""
        message_model = _get_message_model()
        async with self._sessions.read() as session:
            query = select(message_model).where(
                message_model.team_name == team_name,
                message_model.to_member_name == to_member_name,
                message_model.broadcast.is_(False),
            )

            if from_member_name is not None:
                query = query.where(message_model.from_member_name == from_member_name)

            if unread_only:
                query = query.where(message_model.is_read.is_(False))

            query = query.order_by(message_model.timestamp)
            result = await session.execute(query)
            rows = result.scalars().all()

        if unread_only:
            unread_rows = []
            for row in rows:
                meta = json.loads(row.meta) if row.meta else {}
                if meta.get("delivery_feedback", {}).get(to_member_name, {}).get("state") != "merged":
                    unread_rows.append(row)
            rows = unread_rows
        return await self._hydrate_rows_off_loop(rows)

    async def approval_mail_matches(
        self, session: AsyncSession, team_name: str, member_name: str, leader: str, expected_ids: frozenset[str],
    ) -> bool:
        """Check the prevalidated direct-mail identities inside the claim transaction."""
        model = _get_message_model()
        rows = (await session.execute(select(model.message_id, model.from_member_name).where(
            model.team_name == team_name, model.to_member_name == member_name,
            model.broadcast.is_(False), model.is_read.is_(False),
        ))).all()
        return (
            bool(expected_ids)
            and {row.message_id for row in rows} == expected_ids
            and all(row.from_member_name == leader for row in rows)
            and not await self._broadcast_unread_recipients(session, team_name, only=[member_name])
        )

    async def get_unread_group_members(self, team_name: str) -> List[str]:
        """Read unstarted or failed recipients of explicit group mentions."""
        message_model = _get_message_model()
        async with self._sessions.read() as session:
            read_model = _get_message_read_status_model()
            result = await session.execute(
                select(message_model.meta, TeamMember.member_name)
                .join(TeamMember, TeamMember.team_name == message_model.team_name)
                .outerjoin(read_model, (read_model.team_name == TeamMember.team_name)
                           & (read_model.member_name == TeamMember.member_name))
                .where(
                    message_model.team_name == team_name,
                    message_model.broadcast.is_(True),
                    TeamMember.status.in_((MemberStatus.UNSTARTED.value, MemberStatus.ERROR.value)),
                    TeamMember.role.notin_(("passive_human", "host_managed")),
                    (read_model.read_at.is_(None)) | (message_model.timestamp > read_model.read_at),
                )
            )
            from openjiuwen.agent_teams.group_chat.handler import group_metadata

            members = set()
            for row in result.all():
                if row.member_name in group_metadata(row).get("mentions", []):
                    members.add(row.member_name)
            notification_model = _get_group_notification_model()
            notified = await session.execute(
                select(TeamMember.member_name)
                .join(notification_model, (notification_model.team_name == TeamMember.team_name)
                      & (notification_model.member_name == TeamMember.member_name))
                .where(
                    TeamMember.team_name == team_name,
                    notification_model.consumed_at.is_(None),
                    TeamMember.status.in_((MemberStatus.UNSTARTED.value, MemberStatus.ERROR.value)),
                    TeamMember.role.notin_(("passive_human", "host_managed")),
                )
            )
            members.update(notified.scalars().all())
            return list(members)

    async def create_group_notification(
        self, notification_id: str, team_name: str, member_name: str, message_id: str,
    ) -> bool:
        """Persist one pending notification.

        Returns:
            False when ``notification_id`` already exists; the stored row is left untouched.
        """
        model = _get_group_notification_model()

        async def _op() -> bool:
            async with self._sessions.write() as session:
                if await session.get(model, notification_id) is not None:
                    return False
                session.add(model(
                    notification_id=notification_id, team_name=team_name, member_name=member_name,
                    message_id=message_id, created_at=get_current_time(),
                ))
                try:
                    await session.commit()
                except IntegrityError as exc:
                    original = exc.orig
                    # Some SQLite drivers do not expose extended constraint codes.
                    sqlite_primary_key = (
                        str(original) == f"UNIQUE constraint failed: {model.__tablename__}.notification_id"
                    )
                    postgres_unique = getattr(original, "sqlstate", None) == "23505"
                    mysql_duplicate = original.args[:1] == (1062,)
                    if not (sqlite_primary_key or postgres_unique or mysql_duplicate):
                        raise
                    await session.rollback()
                    # Confirm another writer stored this notification identity.
                    if await session.get(model, notification_id) is None:
                        raise
                    return False
            return True

        return await retry_on_transient(_op, label=f"create_group_notification {notification_id}")

    async def get_broadcast_read_at(self, team_name: str, member_name: str) -> int:
        """Return the existing per-member broadcast watermark in this session."""
        model = _get_message_read_status_model()
        async with self._sessions.read() as session:
            result = await session.execute(select(model.read_at).where(
                model.team_name == team_name, model.member_name == member_name,
            ))
            return result.scalar_one_or_none() or 0

    async def get_broadcast_messages(
        self,
        team_name: str,
        member_name: str,
        unread_only: bool = False,
        from_member_name: Optional[str] = None,
    ) -> List[TeamMessageBase]:
        """Get broadcast messages for a specific member, with read status."""
        message_model = _get_message_model()
        read_status_model = _get_message_read_status_model()
        async with self._sessions.read() as session:
            read_result = await session.execute(
                select(read_status_model).where(
                    read_status_model.member_name == member_name,
                    read_status_model.team_name == team_name,
                )
            )
            read_status = read_result.scalar_one_or_none()
            notification_model = _get_group_notification_model()
            notified = await session.execute(
                select(notification_model.message_id, notification_model.consumed_at).where(
                    notification_model.team_name == team_name,
                    notification_model.member_name == member_name,
                )
            )
            # message_id -> True while any notification is pending for this member.
            notifications: dict[str, bool] = {}
            for item in notified.all():
                notifications[item.message_id] = notifications.get(item.message_id, False) or item.consumed_at is None
            pending_ids = [message_id for message_id, pending in notifications.items() if pending]
            query = select(message_model).where(
                message_model.team_name == team_name,
                message_model.broadcast.is_(True),
            )

            if from_member_name is not None:
                query = query.where(message_model.from_member_name == from_member_name)

            if unread_only and read_status is not None and read_status.read_at is not None:
                query = query.where(
                    (message_model.timestamp > read_status.read_at)
                    | self._receiver_routed_clause(session, message_model)
                    | message_model.message_id.in_(pending_ids)
                )
            query = query.order_by(message_model.timestamp)
            result = await session.execute(query)
            from openjiuwen.agent_teams.group_chat.handler import group_metadata

            rows = []
            # Rows addressed only through a notification ignore the broadcast watermark.
            by_watermark = set()
            for row in result.scalars().all():
                meta = group_metadata(row)
                addressed = member_name in meta["mentions"] if meta else row.from_member_name != member_name
                if addressed:
                    by_watermark.add(row.message_id)
                if addressed or (meta and row.message_id in notifications):
                    rows.append(row)

        if unread_only:
            unread_rows = []
            read_at = read_status.read_at if read_status is not None else None
            for row in rows:
                has_pending_notification = notifications.get(row.message_id)
                after_watermark = read_at is None or row.timestamp > read_at
                unread_by_watermark = row.message_id in by_watermark and after_watermark
                feedback_unread = self._feedback_unread(row.meta, member_name)
                if has_pending_notification or (row.message_id in by_watermark and (
                    feedback_unread if feedback_unread is not None else unread_by_watermark
                )):
                    unread_rows.append(row)
            rows = unread_rows
        return await self._hydrate_rows_off_loop(rows)

    async def get_team_messages(self, team_name: str, broadcast: Optional[bool] = None) -> List[TeamMessageBase]:
        """Get all messages for a team (without read status)."""
        message_model = _get_message_model()
        async with self._sessions.read() as session:
            query = select(message_model).where(message_model.team_name == team_name)

            if broadcast is not None:
                query = query.where(message_model.broadcast.is_(broadcast))

            query = query.order_by(message_model.timestamp)
            result = await session.execute(query)
            rows = result.scalars().all()
        return await self._hydrate_rows_off_loop(rows)

    async def has_unread_messages(self, team_name: str, *, include_broadcast: bool = True) -> bool:
        """Return True if any team message is still unread by its intended reader.

        Direct messages: unread when ``is_read`` is False and the recipient is
        a roster member that has not already reached SHUTDOWN / DORMANT. Broadcast messages:
        read state is a per-member high-water mark in MessageReadStatus, so a
        broadcast is unread by reachable member M when M is not its sender and M's
        watermark does not yet cover the broadcast timestamp. This honors
        ``is_read`` as-is — messages addressed to consumer-less members (the
        ``user`` pseudo-member, human_agent) are marked read on write or
        auto-acked by the leader, so they do not block completion.

        Args:
            team_name: Team identifier.
            include_broadcast: When False, only direct (point-to-point)
                messages count toward the unread check; the broadcast
                watermark comparison is skipped. Defaults to True to keep
                the original behavior.

        Returns:
            True if at least one matching message has not been read.
        """
        async with self._sessions.read() as session:
            if await self._direct_unread_recipients(session, team_name, only=None, probe=True):
                return True
            if not include_broadcast:
                return False
            return bool(await self._broadcast_unread_recipients(session, team_name, only=None))

    async def members_with_unread(self, team_name: str, member_names: list[str]) -> set[str]:
        """Return the subset of ``member_names`` that still have unread input.

        Same two readers as ``has_unread_messages`` (direct rows, then the
        broadcast watermark), narrowed to the named members. Feeds the
        scheduler's retirement scan and the dormant settle gate (F_118): a
        member that has not yet read what was sent to it is not done, even
        with an empty task board.
        """
        if not member_names:
            return set()
        async with self._sessions.read() as session:
            pending = await self._direct_unread_recipients(session, team_name, only=member_names, probe=False)
            remaining = [name for name in member_names if name not in pending]
            if remaining:
                pending |= await self._broadcast_unread_recipients(session, team_name, only=remaining)
            return pending

    async def _direct_unread_recipients(
        self,
        session: AsyncSession,
        team_name: str,
        *,
        only: list[str] | None,
        probe: bool,
    ) -> set[str]:
        """Recipients (restricted to ``only`` when given) holding an unread direct row.

        Only roster members outside ``_UNREAD_EXEMPT_STATUSES`` count — the
        same reader set as the broadcast watermark. A name with no member row
        (e.g. a scheduled-dispatch temp reviewer such as ``verifier_1``) has no
        mailbox consumer, so a row addressed to it can never be read and must
        not hold the team open. ``probe`` stops at the first hit (the yes/no
        completion check needs no roster).
        """
        message_model = _get_message_model()
        recipient_can_read = (
            select(TeamMember.member_name)
            .where(
                TeamMember.team_name == message_model.team_name,
                TeamMember.member_name == message_model.to_member_name,
                TeamMember.role != "host_managed",
                TeamMember.status.not_in(_UNREAD_EXEMPT_STATUSES),
            )
            .exists()
        )
        stmt = (
            select(message_model.to_member_name)
            .where(
                message_model.team_name == team_name,
                message_model.broadcast.is_(False),
                message_model.is_read.is_(False),
                recipient_can_read,
            )
            .distinct()
        )
        if only is not None:
            stmt = stmt.where(message_model.to_member_name.in_(only))
        if probe:
            stmt = stmt.limit(1)
        return {row.to_member_name for row in (await session.execute(stmt)).all()}

    async def _broadcast_unread_recipients(
        self,
        session: AsyncSession,
        team_name: str,
        *,
        only: list[str] | None,
    ) -> set[str]:
        """Members (restricted to ``only`` when given) with a broadcast above their read watermark.

        Group messages count only for mentioned non-passive members; ordinary
        broadcasts for everyone but the sender. Host-managed members and exempt statuses never count.
        """
        message_model = _get_message_model()
        read_status_model = _get_message_read_status_model()
        covered_by_watermark = (
            select(read_status_model.member_name)
            .where(
                read_status_model.member_name == TeamMember.member_name,
                read_status_model.team_name == team_name,
                read_status_model.read_at >= message_model.timestamp,
            )
            .exists()
        )
        stmt = (
            select(
                message_model.meta, message_model.from_member_name,
                TeamMember.member_name, TeamMember.role, covered_by_watermark.label("covered"),
            )
            .join(TeamMember, TeamMember.team_name == message_model.team_name)
            .where(
                message_model.team_name == team_name,
                message_model.broadcast.is_(True),
                TeamMember.status.not_in(_UNREAD_EXEMPT_STATUSES),
                TeamMember.role != "host_managed",
                ~covered_by_watermark | self._receiver_routed_clause(session, message_model),
            )
        )
        if only is not None:
            stmt = stmt.where(TeamMember.member_name.in_(only))
        from openjiuwen.agent_teams.group_chat.handler import group_metadata

        pending: set[str] = set()
        for row in (await session.execute(stmt)).all():
            unread = self._feedback_unread(row.meta, row.member_name)
            if unread is False or (unread is None and row.covered):
                continue
            meta = group_metadata(row)
            if meta:
                if row.role != "passive_human" and row.member_name in meta["mentions"]:
                    pending.add(row.member_name)
            elif row.member_name != row.from_member_name:
                pending.add(row.member_name)
        notification_model = _get_group_notification_model()
        notified = (
            select(TeamMember.member_name)
            .join(notification_model, (notification_model.team_name == TeamMember.team_name)
                  & (notification_model.member_name == TeamMember.member_name))
            .where(
                TeamMember.team_name == team_name,
                notification_model.consumed_at.is_(None),
                TeamMember.status.not_in(_UNREAD_EXEMPT_STATUSES),
                TeamMember.role.notin_(("passive_human", "host_managed")),
            )
        )
        if only is not None:
            notified = notified.where(TeamMember.member_name.in_(only))
        pending.update((await session.execute(notified)).scalars().all())
        return pending

    async def _mark_read_in_session(
        self,
        session: AsyncSession,
        message_id: str,
        member_name: str,
    ) -> bool:
        """Apply read state for one message within an existing session.

        No commit — the caller owns the transaction boundary so single and
        batch marks share one code path. Returns True when the read state
        was applied (caller should commit), False when the message is
        missing or the member / validation check fails.

        Idempotent: re-marking a direct message or advancing a broadcast
        watermark to an already-covered timestamp is a no-op-safe write, so
        the caller may safely retry the enclosing transaction on a locked
        database.
        """
        message_model = _get_message_model()
        read_status_model = _get_message_read_status_model()

        result = await session.execute(select(message_model).where(message_model.message_id == message_id))
        message = result.scalar_one_or_none()
        if not message:
            team_logger.error("Message %s not found", message_id)
            return False

        if member_name == "user":
            if message.broadcast:
                team_logger.error("'user' pseudo-member cannot read broadcast message %s", message_id)
                return False
        else:
            result = await session.execute(
                select(TeamMember).where(
                    TeamMember.member_name == member_name,
                    TeamMember.team_name == message.team_name,
                )
            )
            member = result.scalar_one_or_none()
            if not member:
                team_logger.error("Member %s not found", member_name)
                return False

        if message.broadcast and self._feedback_unread(message.meta, member_name) is not None:
            meta = json.loads(message.meta)
            meta["delivery_feedback"].setdefault(member_name, {})["handled"] = True
            message.meta = json.dumps(meta, ensure_ascii=False)
            return True

        if message.broadcast:
            read_result = await session.execute(
                select(read_status_model).where(
                    read_status_model.member_name == member_name,
                    read_status_model.team_name == message.team_name,
                )
            )
            read_status = read_result.scalar_one_or_none()
            if read_status is None:
                read_status = read_status_model(
                    member_name=member_name,
                    team_name=message.team_name,
                    read_at=message.timestamp,
                )
                session.add(read_status)
                # Flush the pending INSERT so a second broadcast id in the same
                # batch transaction sees this watermark row on its SELECT. The
                # session runs autoflush=False, so without this the next
                # broadcast re-inserts the same (member_name, team_name) PK and
                # the commit hits a UNIQUE violation. Flush holds no fsync — the
                # single commit still batches the whole drain into one.
                await session.flush()
            elif read_status.read_at is None or message.timestamp > read_status.read_at:
                read_status.read_at = message.timestamp
            # Commit the group receipt and read watermark in the same transaction.
            meta = json.loads(message.meta or "{}")
            if meta.get("type") == "group_chat":
                entry = meta.get("delivery_feedback", {}).get(member_name)
                if entry and entry.get("mode") and entry.get("state") == "pending":
                    entry.update(handled=True, state="submitted")
                    message.meta = json.dumps(meta, ensure_ascii=False)
            notification_model = _get_group_notification_model()
            pending = (
                notification_model.team_name == message.team_name,
                notification_model.member_name == member_name,
                notification_model.message_id == message_id,
                notification_model.consumed_at.is_(None),
            )
            # Most broadcasts carry no notification; skip the write and the clock read for them.
            found = await session.execute(select(notification_model.notification_id).where(*pending).limit(1))
            if found.first() is not None:
                await session.execute(
                    update(notification_model).where(*pending).values(consumed_at=get_current_time())
                )
        else:
            message.is_read = True

        return True

    async def mark_message_read(self, message_id: str, member_name: str) -> bool:
        """Mark a message as read by a member (works for both direct and broadcast messages)."""

        async def _op() -> bool:
            async with self._sessions.write() as session:
                marked = await self._mark_read_in_session(session, message_id, member_name)
                if marked:
                    await session.commit()
            if marked:
                team_logger.info("Message %s marked as read by %s", message_id, member_name)
            return marked

        return await retry_on_locked(_op, on_locked_result=False, label=f"mark_message_read {message_id}")

    async def mark_messages_read(self, message_ids: List[str], member_name: str) -> int:
        """Mark several messages read for one member in a single transaction.

        Batches the whole mailbox drain into one commit (one fsync) — the
        dominant write-throughput lever on SQLite. Direct messages are marked
        with a single set-based ``UPDATE ... WHERE message_id IN (...)`` rather
        than one SELECT+write per id, so draining a busy inbox costs a constant
        few statements instead of ``O(n)`` round-trips. Broadcasts keep the
        per-message watermark path (they are few — the manager layer collapses
        them to the newest before the DAO). Skips ids that are missing or fail
        validation; returns the number actually marked.

        Args:
            message_ids: Message ids to mark read, in delivery order.
            member_name: Member reading the messages.

        Returns:
            Count of messages whose read state was applied.
        """
        if not message_ids:
            return 0

        message_model = _get_message_model()

        async def _op() -> int:
            async with self._sessions.write() as session:
                # One SELECT for every target row — missing ids simply drop out.
                result = await session.execute(select(message_model).where(message_model.message_id.in_(message_ids)))
                messages = result.scalars().all()
                if not messages:
                    return 0

                direct = [m for m in messages if not m.broadcast]
                broadcasts = [m for m in messages if m.broadcast]

                marked = 0
                # Direct messages: one set-based UPDATE for the whole batch.
                direct_ids = await self._eligible_direct_ids(session, direct, member_name)
                if direct_ids:
                    await session.execute(
                        update(message_model).where(message_model.message_id.in_(direct_ids)).values(is_read=True)
                    )
                    marked += len(direct_ids)

                # Broadcasts: per-message watermark advance (few in practice).
                for message in broadcasts:
                    if await self._mark_read_in_session(session, message.message_id, member_name):
                        marked += 1

                if marked:
                    await session.commit()
                return marked

        return await retry_on_locked(_op, on_locked_result=0, label=f"mark_messages_read ({len(message_ids)})")

    async def _eligible_direct_ids(
        self,
        session: AsyncSession,
        direct_messages: List[TeamMessageBase],
        member_name: str,
    ) -> List[str]:
        """Return the direct-message ids ``member_name`` is allowed to ack.

        Mirrors the per-message validation of ``_mark_read_in_session`` but in
        one roster query: the ``user`` pseudo-member may ack any direct message
        without a roster row; every other member must exist in the message's
        team. Messages whose team lacks the member are dropped (not marked),
        matching the single-message path's "member not found -> skip".
        """
        if not direct_messages:
            return []
        if member_name == "user":
            return [m.message_id for m in direct_messages]
        teams = {m.team_name for m in direct_messages}
        result = await session.execute(
            select(TeamMember.team_name).where(
                TeamMember.member_name == member_name,
                TeamMember.team_name.in_(teams),
            )
        )
        valid_teams = set(result.scalars().all())
        return [m.message_id for m in direct_messages if m.team_name in valid_teams]
