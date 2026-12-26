# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Agent Team Messaging Module

This module provides messaging functionality for team members and team leader.
"""

import json
import uuid
from typing import (
    List,
    Optional,
)

from openjiuwen.agent_teams.schema.status import TaskStatus
from openjiuwen.agent_teams.messager import Messager
from openjiuwen.agent_teams.schema.events import (
    BroadcastEvent,
    EventMessage,
    MessageEvent,
    TeamTopic,
)
from openjiuwen.agent_teams.context import get_session_id
from openjiuwen.agent_teams.tools.database import TeamDatabase, TeamMessageBase
from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import raise_error
from openjiuwen.core.common.logging import team_logger


MODE_KEY = "private_delivery_mode"
MODES = ("steer", "follow_up", "abort")
ACTIVE_TASKS = frozenset(
    status.value for status in (TaskStatus.PLANNING, TaskStatus.IN_PROGRESS, TaskStatus.IN_REVIEW)
)


def message_metadata(message):
    raw = getattr(message, "meta", None)
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def read_delivery(message):
    raw = message_metadata(message)
    if getattr(message, "broadcast", False) or raw.get(MODE_KEY) not in MODES:
        return None, {}
    tasks = raw.get("target_tasks")
    return raw[MODE_KEY], tasks if isinstance(tasks, dict) else {}


def is_receiver_routed(message):
    return getattr(message, "broadcast", False) and message_metadata(message).get("receiver_routed") is True


def parse_approval_message(msg: TeamMessageBase) -> dict | None:
    """Recognize control mail independently of its validity and sender."""
    if msg.protocol != "json" or not msg.content or msg.broadcast:
        return None
    try:
        data = json.loads(msg.content)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(data, dict) or data.get("type") != "tool_approval_result":
        return None
    return data


def validate_approval_payload(data: dict) -> dict | None:
    """Keep historical optional nulls compatible without coercing decisions."""
    tool_call_id = data.get("tool_call_id")
    if not isinstance(tool_call_id, str) or not tool_call_id.strip() or not isinstance(data.get("approved"), bool):
        return None
    feedback = data.get("feedback", "")
    auto_confirm = data.get("auto_confirm", False)
    if feedback is None:
        feedback = ""
    if auto_confirm is None:
        auto_confirm = False
    if not isinstance(feedback, str) or not isinstance(auto_confirm, bool):
        return None
    return {
        "tool_call_id": tool_call_id,
        "approved": data["approved"],
        "feedback": feedback,
        "auto_confirm": auto_confirm,
    }


class TeamMessageManager:
    """Team Message Manager

    This class provides messaging functionality for team communication.
    Both team leader and members can use this class to send messages.

    Attributes:
        team_name: Team identifier
        member_name: Current member identifier, used as sender in messages
        db: Team database instance
        messager: Messager instance for event publishing
    """

    def __init__(
        self,
        team_name: str,
        member_name: str,
        db: TeamDatabase,
        messager: Messager | None,
    ):
        """Initialize team messaging manager

        Args:
            team_name: Team identifier
            member_name: Current member identifier
            db: Team database instance
            messager: Transport for event publishing; None permits offline direct messages
        """
        self.team_name = team_name
        self.member_name = member_name
        self.db = db
        self.messager = messager

    async def _publication_exists(
        self, message_id: str, sender: str, content: str, to: str | None,
        broadcast: bool, protocol: str, meta: dict | None = None,
    ) -> bool:
        """Validate a stable ID used by a retried Meeting publication."""
        row = await self.db.message.get_message(message_id)
        if row is None:
            return False
        if (row.team_name, row.from_member_name, row.content, row.to_member_name,
                row.broadcast, row.protocol) != (self.team_name, sender, content, to, broadcast, protocol):
            raise_error(StatusCode.AGENT_TEAM_STATE_INVALID, reason="Message ID belongs to different content")
        stored_meta = json.loads(row.meta) if row.meta else None
        if broadcast and isinstance(stored_meta, dict) and stored_meta.get("receiver_routed") is True:
            # Recipient decisions can change between publication attempts.
            stored_meta["delivery_feedback"] = {}
        if stored_meta != (meta or None):
            raise_error(StatusCode.AGENT_TEAM_STATE_INVALID, reason="Message ID belongs to different metadata")
        return True

    async def host_managed_recipients(self, names: list[str]) -> set[str]:
        """Identify direct recipients that require a public group mention instead."""
        return await self.db.member.host_managed_members(self.team_name, names)

    async def send_message(
        self,
        content: str,
        to_member_name: str,
        from_member_name: str | None = None,
        protocol: str = "plain",
        meta: dict | None = None,
        *,
        message_id: str | None = None,
    ) -> Optional[str]:
        """Send a point-to-point message.

        Args:
            content: Message content. Empty for a templated framework message,
                whose text is rendered from ``meta`` at delivery time.
            to_member_name: Recipient member ID.
            from_member_name: Override sender ID. Defaults to self.member_name.
            protocol: Message format — ``"plain"`` for normal text,
                ``"json"`` for structured payloads.
            meta: Framework-owned metadata, e.g. a scheduler template or
                validated private delivery mode. Callers of the send_message
                tool cannot provide arbitrary metadata.
            message_id: Optional stable publication ID.

        Returns:
            The persisted message ID, or None if the recipient is host-managed
            or persistence failed.
        """
        if await self.host_managed_recipients([to_member_name]):
            team_logger.warning("Direct message rejected for host-managed recipient %s", to_member_name)
            return None
        sender = from_member_name or self.member_name
        supplied_id = message_id is not None
        message_id = message_id or str(uuid.uuid4())
        exists = supplied_id and await self._publication_exists(
            message_id, sender, content, to_member_name, False, protocol, meta,
        )

        success = exists or await self.db.message.create_message(
            message_id=message_id,
            team_name=self.team_name,
            from_member_name=sender,
            content=content,
            to_member_name=to_member_name,
            broadcast=False,
            is_read=False,
            protocol=protocol,
            meta=meta,
        )
        if not success and supplied_id:
            success = await self._publication_exists(message_id, sender, content, to_member_name, False, protocol, meta)
        if not success:
            team_logger.error(f"Failed to create message {message_id}")
            return None

        if self.messager is None:
            return message_id

        try:
            await self.messager.publish(
                topic_id=TeamTopic.MESSAGE.build(get_session_id(), self.team_name),
                message=EventMessage.from_event(
                    MessageEvent(
                        message_id=message_id,
                        team_name=self.team_name,
                        from_member_name=sender,
                        to_member_name=to_member_name,
                    )
                ),
            )
            team_logger.debug(f"Message event published: {message_id}")
        except Exception as e:
            team_logger.error(f"Failed to publish message event for {message_id}: {e}")

        team_logger.debug(f"Message sent from {sender} to {to_member_name}: {message_id}")
        return message_id

    async def broadcast_message(
        self,
        content: str,
        from_member_name: str | None = None,
        *,
        message_id: str | None = None,
        protocol: str = "plain",
        receiver_routed: bool = False,
    ) -> Optional[str]:
        """Send a broadcast message.

        Args:
            content: Message content.
            from_member_name: Override sender ID. Defaults to
                ``self.member_name``.
            message_id: Optional stable publication ID.
            protocol: Message format (``"plain"`` / ``"json"``).
            receiver_routed: Let recipients choose how to handle delivery.
        """
        sender = from_member_name or self.member_name
        supplied_id = message_id is not None
        message_id = message_id or str(uuid.uuid4())
        meta = {"receiver_routed": True, "delivery_feedback": {}} if receiver_routed else None
        exists = supplied_id and await self._publication_exists(message_id, sender, content, None, True, protocol, meta)

        success = exists or await self.db.message.create_message(
            message_id=message_id,
            team_name=self.team_name,
            from_member_name=sender,
            content=content,
            to_member_name=None,
            broadcast=True,
            protocol=protocol,
            meta=meta,
        )
        if not success and supplied_id:
            success = await self._publication_exists(message_id, sender, content, None, True, protocol, meta)
        if not success:
            team_logger.error(f"Failed to create broadcast message {message_id}")
            return None

        await self.publish_broadcast(message_id, sender, receiver_routed=receiver_routed)
        return message_id

    async def publish_broadcast(
        self, message_id: str, from_member_name: str, *, receiver_routed: bool = False,
    ) -> None:
        """Publish an already persisted broadcast (also used after group history sync)."""
        try:
            await self.messager.publish(
                topic_id=TeamTopic.MESSAGE.build(get_session_id(), self.team_name),
                message=EventMessage.from_event(
                    BroadcastEvent(
                        message_id=message_id,
                        team_name=self.team_name,
                        from_member_name=from_member_name,
                        receiver_routed=receiver_routed,
                    )
                ),
            )
            team_logger.debug(f"Broadcast event published: {message_id}")
        except Exception as e:
            team_logger.error(f"Failed to publish broadcast event for {message_id}: {e}")

        team_logger.debug(f"Broadcast message sent from {from_member_name}: {message_id}")

    async def multicast_message(
        self,
        content: str,
        to_member_names: List[str],
        from_member_name: str | None = None,
        protocol: str = "plain",
        *,
        message_ids: list[str] | None = None,
    ) -> List[str]:
        """Send identical content to several members as N point-to-point messages.

        Persists all recipients in a SINGLE DB transaction (one fsync) via
        ``create_direct_messages`` instead of N separate ``send_message``
        writes — this is the multicast write-tail optimization. Message events
        are published per recipient AFTER the commit; the messager bus runs off
        the DB write lock, so the fan-out never extends the write critical
        section.

        Args:
            content: Shared message body.
            to_member_names: Recipient member ids (caller de-duplicates /
                validates existence; empty list is a no-op).
            from_member_name: Override sender id. Defaults to
                ``self.member_name``.
            protocol: Message format (``"plain"`` / ``"json"``).
            message_ids: Optional distinct publication IDs in recipient order.

        Returns:
            The persisted message IDs in recipient order, or an empty list
            if the batch is empty, includes a host-managed recipient, or fails.
        """
        sender = from_member_name or self.member_name
        if not to_member_names:
            return []

        blocked = await self.host_managed_recipients(to_member_names)
        if blocked:
            team_logger.warning("Multicast rejected for host-managed recipients %s", sorted(blocked))
            return []

        if message_ids is not None and len(message_ids) != len(to_member_names):
            raise_error(StatusCode.AGENT_TEAM_CONFIG_INVALID, reason="One message ID is required per recipient")
        if message_ids is not None and len(set(message_ids)) != len(message_ids):
            raise_error(StatusCode.AGENT_TEAM_CONFIG_INVALID, reason="Message IDs must be unique per recipient")
        pairs = list(zip(message_ids, to_member_names)) if message_ids is not None else [
            (str(uuid.uuid4()), to) for to in to_member_names
        ]
        meta = {"delivery_source": "default"}
        missing = []
        for message_id, to in pairs:
            if message_ids is None or not await self._publication_exists(
                message_id, sender, content, to, False, protocol, meta,
            ):
                missing.append((message_id, to))
        created = await self.db.message.create_direct_messages(
            team_name=self.team_name, from_member_name=sender, content=content,
            recipients=missing, protocol=protocol, meta=meta,
        ) if missing else 0
        if created != len(missing):
            if message_ids is None:
                team_logger.error("Multicast batch write failed for team %s", self.team_name)
                return []
            for message_id, to in missing:
                if not await self._publication_exists(message_id, sender, content, to, False, protocol, meta):
                    team_logger.error(
                        "Multicast batch write failed for team %s: message %s missing", self.team_name, message_id,
                    )
                    return []

        for message_id, to_member_name in pairs:
            try:
                await self.messager.publish(
                    topic_id=TeamTopic.MESSAGE.build(get_session_id(), self.team_name),
                    message=EventMessage.from_event(
                        MessageEvent(
                            message_id=message_id,
                            team_name=self.team_name,
                            from_member_name=sender,
                            to_member_name=to_member_name,
                        )
                    ),
                )
            except Exception as e:
                team_logger.error(f"Failed to publish message event for {message_id}: {e}")

        team_logger.debug(f"Multicast sent from {sender} to {len(pairs)} members")
        return [message_id for message_id, _ in pairs]

    async def get_messages(
        self,
        to_member_name: str,
        unread_only: bool = False,
        from_member_name: Optional[str] = None,
    ) -> List[TeamMessageBase]:
        """Get direct (point-to-point) messages for a member

        Args:
            to_member_name: Member ID who is recipient of the messages
            unread_only: Whether to only return unread messages
            from_member_name: Optional filter for messages from a specific sender

        Returns:
            List of TeamMessage objects

        Example:
            # Get all direct messages for a member
            messages = messaging.get_messages(to_member_name="member1")

            # Get unread direct messages for a member
            messages = messaging.get_messages(to_member_name="member1", unread_only=True)

            # Get direct messages from a specific sender
            messages = messaging.get_messages(to_member_name="member1", from_member_name="leader")
        """
        return await self.db.message.get_messages(
            team_name=self.team_name,
            to_member_name=to_member_name,
            unread_only=unread_only,
            from_member_name=from_member_name,
        )

    async def get_broadcast_messages(
        self,
        member_name: str,
        unread_only: bool = False,
        from_member_name: Optional[str] = None,
    ) -> List[TeamMessageBase]:
        """Get broadcast messages for a member, with read status

        Args:
            member_name: Member ID to check read status for
            unread_only: Whether to only return unread broadcast messages
            from_member_name: Optional filter for messages from a specific sender

        Returns:
            List of TeamMessage objects

        Example:
            # Get all broadcast messages for a member
            messages = messaging.get_broadcast_messages(member_name="member1")

            # Get unread broadcast messages for a member
            messages = messaging.get_broadcast_messages(member_name="member1", unread_only=True)

            # Get broadcast messages from a specific sender
            messages = messaging.get_broadcast_messages(member_name="member1", from_member_name="leader")
        """
        return await self.db.message.get_broadcast_messages(
            team_name=self.team_name,
            member_name=member_name,
            unread_only=unread_only,
            from_member_name=from_member_name,
        )

    async def get_team_messages(self, team_name: str) -> List[TeamMessageBase]:
        """Get all messages for a team

        Args:
            team_name: Team ID

        Returns:
            List of TeamMessage objects
        """
        return await self.db.message.get_team_messages(team_name=team_name)

    async def has_unread_messages(self, *, include_broadcast: bool = True) -> bool:
        """Whether any team message is still unread by its intended reader.

        Args:
            include_broadcast: When False, only direct (point-to-point)
                messages count toward the check; broadcast messages are
                excluded. Defaults to True.

        Returns:
            True if at least one matching message has not been read by its
            intended reader.
        """
        return await self.db.message.has_unread_messages(self.team_name, include_broadcast=include_broadcast)

    async def members_with_unread(self, member_names: list[str]) -> set[str]:
        """Subset of ``member_names`` with unread direct or broadcast input."""
        return await self.db.message.members_with_unread(self.team_name, member_names)

    async def mark_message_read(self, message_id: str, member_name: str) -> bool:
        """Mark a message as read by a member

        Args:
            message_id: Message ID to mark as read
            member_name: Member ID who is reading the message

        Returns:
            True if successful, False otherwise

        Example:
            success = messaging.mark_message_read(message_id="msg_123", member_name="member1")
        """
        success = await self.db.message.mark_message_read(message_id=message_id, member_name=member_name)
        if success:
            team_logger.debug(f"Message {message_id} marked as read by {member_name}")
        else:
            team_logger.error(f"Failed to mark message {message_id} as read by {member_name}")
        return success

    async def mark_messages_read(self, messages: List[TeamMessageBase], member_name: str) -> int:
        """Mark a batch of delivered messages read for one member.

        Takes the raw message objects (not ids) so this layer — which owns
        read-state semantics — can honour the two read models before handing
        a safe id list to the DAO:

          - Direct messages each flip their own ``is_read`` row, so every
            direct id is kept.
          - Broadcast read state is a per-member watermark: one
            ``(member, team)`` row keyed by the newest read broadcast
            timestamp. Marking the newest broadcast advances the watermark
            past every older one, so only that single id is kept. Passing
            more than one broadcast id to the DAO in one transaction would
            re-insert the same ``(member, team)`` primary key and the commit
            would raise ``UNIQUE constraint failed``, rolling back the whole
            batch and stalling the mailbox. Collapsing broadcasts here keeps
            that invariant out of every caller (handler, external client,
            stress harness).

        The DAO write stays a single transaction (one fsync) — the dominant
        write-throughput lever on SQLite.

        Args:
            messages: Delivered message objects to mark read.
            member_name: Member who read the messages.

        Returns:
            Count of messages whose read state was applied.
        """
        if not messages:
            return 0

        direct_ids = [m.message_id for m in messages if not m.broadcast]
        tracked = []
        for message in messages:
            if message.broadcast and "delivery_feedback" in message_metadata(message):
                tracked.append(message)
        broadcasts = [m for m in messages if m.broadcast and m not in tracked]
        ids = list(direct_ids) + [m.message_id for m in tracked]
        if broadcasts:
            newest_broadcast = max(broadcasts, key=lambda m: m.timestamp)
            ids.append(newest_broadcast.message_id)
        if not ids:
            return 0

        marked = await self.db.message.mark_messages_read(ids, member_name)
        if marked:
            team_logger.debug("Marked %d messages read by %s", marked, member_name)
        return marked
