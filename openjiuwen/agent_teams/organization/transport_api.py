# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Leader-facing TransportAPI for organization member messaging."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from openjiuwen.agent_teams.messager import Messager, PyZmqMessager
from openjiuwen.agent_teams.organization.events import OrgEvent, OrgTopic
from openjiuwen.agent_teams.schema.events import EventMessage


def create_message_id() -> str:
    return f"org-msg-{uuid.uuid4().hex[:12]}"


@dataclass(frozen=True)
class NegotiationRequest:
    from_team_id: str
    to_team_id: str


@dataclass(frozen=True)
class NegotiationResult:
    transport_type: str  # "inprocess" | "pyzmq"


@dataclass(frozen=True)
class TransportResult:
    success: bool
    message_id: str | None = None
    reason: str | None = None


class TransportAPI:
    """一个已加入 Organization 的 Team Leader 持有一个 TransportAPI。"""

    def __init__(
        self,
        *,
        organization_id: str,
        session_id: str,
        from_team_id: str,
        messager: Messager,
    ) -> None:
        self.organization_id = organization_id
        self.session_id = session_id
        self.from_team_id = from_team_id
        self.messager = messager

    async def negotiate(self, request: NegotiationRequest) -> NegotiationResult:
        """Report the transport selected for this organization session."""
        return NegotiationResult(transport_type="pyzmq" if isinstance(self.messager, PyZmqMessager) else "inprocess")

    async def deliver(
        self,
        content: str,
        to_team_id: str,
        *,
        message_id: str | None = None,
    ) -> TransportResult:
        """向目标 Team Leader 投递消息通知。

        正文应由调用方先写入 Store；inbox 事件只携带 ``message_id``，不含 content。
        """

        if not content:
            return TransportResult(success=False, reason="content is required")
        if not to_team_id:
            return TransportResult(success=False, reason="to_team_id is required")
        if self.messager is None:
            return TransportResult(success=False, reason="messager is not configured")

        message_id = message_id or create_message_id()
        topic = OrgTopic.TEAM_INBOX.build(self.session_id, self.organization_id, to_team_id)
        event = EventMessage(
            event_type=OrgEvent.LEADER_MESSAGE,
            payload={
                "message_id": message_id,
                "organization_id": self.organization_id,
                "from_team_id": self.from_team_id,
                "to_team_id": to_team_id,
            },
            sender_id=self.from_team_id,
        )
        try:
            await self.messager.publish(topic, event)
        except Exception as exc:
            return TransportResult(success=False, message_id=message_id, reason=str(exc) or type(exc).__name__)
        return TransportResult(success=True, message_id=message_id)

    async def shutdown(self) -> None:
        """预留接口，暂不实现。"""

        return None

__all__ = [
    "NegotiationRequest",
    "NegotiationResult",
    "TransportAPI",
    "TransportResult",
    "create_message_id",
]
