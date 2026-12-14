# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Agent-lifecycle coordination events.

Owns the inner USER_INPUT bootstrap path plus the TEAM_STANDBY /
TEAM_CLEANED / TOOL_APPROVAL_RESULT signals that pause / tear down /
resume the local agent. Stateless — defers to ``DispatcherHost`` for
all behavior.
"""

from __future__ import annotations

from typing import ClassVar

from openjiuwen.agent_teams.agent.coordination.event_bus import (
    InnerEventMessage,
    InnerEventType,
)
from openjiuwen.agent_teams.agent.coordination.handlers.base import BaseCoordinationHandler
from openjiuwen.agent_teams.schema.events import EventMessage, TeamEvent
from openjiuwen.agent_teams.schema.team import TeamRole
from openjiuwen.core.common.logging import team_logger


class AgentLifecycleHandler(BaseCoordinationHandler):
    """Handle USER_INPUT / STANDBY / CLEANED / TOOL_APPROVAL_RESULT.

    These events drive the local agent's lifecycle directly: bootstrap
    user input, pause polling on team standby, tear down on team
    cleanup (non-leader only), resume HITL interrupt on tool-approval
    result.
    """

    EVENT_METHOD_MAP: ClassVar[dict[str, str]] = {
        # Inner events (InnerEventType is a str-Enum; use .value for pure str)
        InnerEventType.USER_INPUT.value: "on_user_input",
        # Lifecycle (TeamEvent members are bare str constants, no .value)
        TeamEvent.STANDBY: "on_standby",
        TeamEvent.CLEANED: "on_cleaned",
        TeamEvent.MEETING_STATE_CHANGED: "on_meeting_state_changed",
        # Tool approval
        TeamEvent.TOOL_APPROVAL_RESULT: "on_tool_approval_result",
        TeamEvent.TASK_PLAN_RESPONSE: "on_task_plan_response",
    }

    async def on_user_input(self, event: InnerEventMessage) -> None:
        """Forward ``coordination bootstrap`` user input to the agent.

        Routing decisions (``@<member> body`` etc.) happen at the
        runtime dispatch boundary in
        ``TeamRuntimeManager._dispatch_god_view`` — by the time input
        reaches the inner event bus it is already aimed at this agent.
        """
        content = event.payload.get("content", "")
        team_logger.info("user_input → deliver_input")
        note = getattr(self._round, "note_user_input_delivered", None)
        if callable(note):
            note()
        await self._round.deliver_input(
            content,
            run_context=event.payload.get("run_context"),
        )
        # Goal mode: the request becomes the leader's goal only after it has
        # been delivered. Opened first, the goal would start its own round on
        # the idle leader and the same request would then be handled twice.
        open_goal = getattr(self._round, "open_user_goal", None)
        if callable(open_goal):
            await open_goal(content)

    async def on_meeting_state_changed(self, event: EventMessage) -> None:
        """Refresh the local flag after another process changes meeting state."""
        if self._infra.team_backend is not None:
            await self._infra.team_backend.get_meeting()

    async def on_standby(self, event: EventMessage) -> None:
        """Pause periodic polling on TEAM_STANDBY."""
        member_name = self._blueprint.member_name
        team_logger.info("[{}] received TEAM_STANDBY, pausing polls", member_name)
        await self._poll.pause_polls()

    async def on_cleaned(self, event: EventMessage) -> None:
        """Tear down on TEAM_CLEANED for non-leader members.

        The leader must NEVER ``shutdown_self`` from its own CLEANED
        event: persistent leaders have to survive ``clean_team`` to
        accept the next interaction. For a TEMPORARY-team leader the
        round-end teardown is driven NOT by this bus event but by
        ``StreamController._on_idle_settled`` checking
        ``state.team_cleaned`` — a latch set synchronously by the
        ``clean_team`` tool's success callback (see
        ``TeamAgent._mark_team_cleaned``) — and closing the stream.
        Relying on this bus event for the leader would race round-end,
        so the leader branch stays a no-op; skipping it is also defense
        in depth on top of the sender_id self-filter at transport level.
        Teammates and human-agent avatars must abandon their loop here so
        they don't spin forever waiting for events on a dead team.
        """
        member_name = self._blueprint.member_name
        if self._blueprint.role == TeamRole.LEADER:
            team_logger.debug("[{}] ignoring TEAM_CLEANED on leader path", member_name)
            return
        team_logger.info("[{}] received TEAM_CLEANED, shutting down coordination", member_name)
        await self._lifecycle.shutdown_self()

    async def on_tool_approval_result(self, event: EventMessage) -> None:
        """Resume a teammate HITL interrupt from a structured approval event."""
        member_name = self._blueprint.member_name
        payload = event.get_payload()
        target_id = payload.member_name

        if target_id is None or target_id != member_name:
            return

        # approve_tool persisted the reply; mailbox polling handles it after
        # the active round settles without queuing a duplicate resume query.
        if self._round.has_in_flight_round():
            team_logger.debug(
                "[{}] deferring approval event for tool_call_id={} to the durable mailbox during an active round",
                member_name,
                payload.tool_call_id,
            )
            return

        from openjiuwen.core.session import InteractiveInput

        interactive_input = InteractiveInput()
        interactive_input.update(
            payload.tool_call_id,
            {
                "approved": payload.approved,
                "feedback": payload.feedback,
                "auto_confirm": payload.auto_confirm,
            },
        )
        team_logger.debug(
            "[{}] received tool approval result for tool_call_id={}, approved={}",
            member_name,
            payload.tool_call_id,
            payload.approved,
        )
        result = await self._round.resume_interrupt(interactive_input)
        if not result.ok:
            team_logger.debug(
                "[{}] approval event not admitted: {}; retaining durable mail",
                member_name,
                result.reason,
            )

    async def on_task_plan_response(self, event: EventMessage) -> None:
        """Handle a leader decision for a submitted member plan."""
        member_name = self._blueprint.member_name
        payload = event.get_payload()
        target_id = payload.member_name

        if target_id is None or target_id != member_name:
            return
        if not getattr(payload, "tool_call_id", ""):
            return

        from openjiuwen.core.session import InteractiveInput

        interactive_input = InteractiveInput()
        interactive_input.update(
            payload.tool_call_id,
            {
                "approved": payload.approved,
                "feedback": payload.feedback,
                "plan_id": getattr(payload, "plan_id", "") or "",
            },
        )
        team_logger.debug(
            "[{}] received task plan response for tool_call_id={}, approved={}",
            member_name,
            payload.tool_call_id,
            payload.approved,
        )
        await self._round.resume_plan_interrupt(interactive_input)
