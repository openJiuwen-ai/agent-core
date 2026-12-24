# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""TeamPermissionRail — team-mode permission guardrail for teammate tool calls.

Extends ``PermissionInterruptRail`` with two team-specific overrides:

1. ``_persist_allow_always()`` returns ``False`` — leader approvals are
   session-scoped and should not be persisted to disk (the team config
   is shared across members; persisting per-member session decisions
   would pollute the shared config and not survive across sessions).
2. ``parse_confirm_payload()`` automatically sets ``decided_by="leader"`` on
   every approval response, returning ``TeamPermissionConfirmResponse`` instead
   of the base ``PermissionConfirmResponse``.

The ``TeamApprovalOrchestrator`` implements ``RequestPermissionConfirmationHook``
and is injected into the rail's ``ToolPermissionHost`` as the hosted confirmation
path.  When ``PermissionEngine`` returns ASK, the orchestrator sends a message
to the leader and returns ``"interrupt"`` to trigger the interrupt flow.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, ClassVar, Optional

from openjiuwen.agent_teams.context import get_session_id
from openjiuwen.agent_teams.rails.confirm_payload import (
    TeamConfirmPayload,
    TeamPermissionConfirmResponse,
)
from openjiuwen.agent_teams.schema.events import (
    EventMessage,
    TeamTopic,
    ToolApprovalResultEvent,
)
from openjiuwen.agent_teams.tools.message_manager import (
    DirectMessageOptions,
    TeamMessageManager,
)
from openjiuwen.core.common.logging import team_logger
from openjiuwen.harness.security.host import (
    PermissionConfirmationRequest,
    PermissionConfirmationResult,
)
from openjiuwen.harness.security.models import (
    PermissionConfirmResponse,
)
from openjiuwen.harness.rails.interrupt.confirm_rail import ConfirmPayload
from openjiuwen.harness.rails.security.tool_security_rail import PermissionInterruptRail

# Align with single-agent / subagent hosted approval TTL; must stay well below
# the Relay team-stall watchdog (~300s) so timeout DENY converges first.
DEFAULT_TEAM_APPROVAL_TIMEOUT_SECONDS = 120.0
TIMEOUT_DENY_FEEDBACK = "approval timed out; denied by system"


class TeamApprovalOrchestrator:
    """Route ASK decisions to the team leader for approval.

    Implements ``RequestPermissionConfirmationHook`` so it can be injected
    into ``ToolPermissionHost.request_permission_confirmation``.  On receiving
    an ASK result, it sends a message to the leader describing the tool call
    and returns ``"interrupt"`` to let the rail suspend the teammate.

    The leader later calls ``approve_tool``, which writes a DB message
    (protocol=json) and publishes a ``ToolApprovalResultEvent``.  The
    teammate reads the approval data from DB on resume.

    If the leader does not call ``approve_tool`` within ``timeout_seconds``,
    this orchestrator injects the same deny resume path as
    ``approve_tool(..., approved=False)`` so the teammate cannot hang until
    an outer stall watchdog kills the round.
    """

    # (team_name, member_name, tool_call_id) -> cancel event set when resolved.
    _PENDING_TIMEOUTS: ClassVar[dict[tuple[str, str, str], asyncio.Event]] = {}

    def __init__(
        self,
        message_manager: TeamMessageManager,
        leader_member_name: str,
        *,
        timeout_seconds: float = DEFAULT_TEAM_APPROVAL_TIMEOUT_SECONDS,
    ) -> None:
        self._message_manager = message_manager
        self._leader_member_name = leader_member_name
        self._timeout_seconds = float(timeout_seconds)
        self._timeout_tasks: dict[str, asyncio.Task[None]] = {}

    @classmethod
    def mark_resolved(
        cls,
        team_name: str,
        member_name: str,
        tool_call_id: str,
    ) -> None:
        """Cancel a pending approval-timeout task after a real approve/deny.

        Called from mailbox / event resume paths when an approval payload is
        admitted so a late timeout cannot double-deny or notify incorrectly.
        """
        if not team_name or not member_name or not tool_call_id:
            return
        event = cls._PENDING_TIMEOUTS.get((team_name, member_name, tool_call_id))
        if event is not None:
            event.set()

    async def handle_approval_request(
        self,
        request: PermissionConfirmationRequest,
    ) -> PermissionConfirmationResult:
        """Send approval request to leader and return ``"interrupt"``."""
        tool_call = request.tool_call
        tool_call_id = tool_call.id if tool_call else ""
        tool_name = tool_call.name if tool_call else ""
        tool_args = PermissionInterruptRail.parse_tool_args(tool_call)
        matched_rule = request.result.matched_rule or "N/A"

        args_preview = PermissionInterruptRail.format_args_preview(tool_args)
        member_name = self._message_manager.member_name

        content = (
            f"Teammate tool approval request (permission: ASK).\n"
            f"Member: {member_name}\n"
            f"Tool call ID: {tool_call_id}\n"
            f"Tool: {tool_name}\n"
            f"Matched rule: {matched_rule}\n"
            f"Arguments:\n{args_preview}\n"
            f"REQUIRED: call approve_tool(member_name={member_name!r}, "
            f"tool_call_id={tool_call_id!r}, approved=true|false). "
            f"send_message does NOT unblock the teammate.\n"
        )

        message_id = await self._message_manager.send_message(
            content=content,
            to_member_name=self._leader_member_name,
        )

        if not message_id:
            team_logger.error(
                "[TeamPermission] approval.request_failed tool=%s member=%s",
                tool_name,
                member_name,
            )
            return None

        team_logger.info(
            "[TeamPermission] approval.request_sent tool=%s member=%s leader=%s",
            tool_name,
            member_name,
            self._leader_member_name,
        )
        self._arm_timeout_deny(tool_call_id=tool_call_id, tool_name=tool_name)
        return "interrupt"

    def _arm_timeout_deny(self, *, tool_call_id: str, tool_name: str) -> None:
        """Schedule system DENY if leader never calls ``approve_tool``."""
        if self._timeout_seconds <= 0 or not tool_call_id:
            return

        previous = self._timeout_tasks.pop(tool_call_id, None)
        if previous is not None and not previous.done():
            previous.cancel()

        # Arm the cancel event synchronously so mark_resolved racing ahead of
        # the task start still cancels the pending timeout.
        member_name = self._message_manager.member_name
        team_name = self._message_manager.team_name
        key = (team_name, member_name, tool_call_id)
        prior_event = self._PENDING_TIMEOUTS.get(key)
        if prior_event is not None:
            prior_event.set()
        cancelled = asyncio.Event()
        self._PENDING_TIMEOUTS[key] = cancelled

        task = asyncio.create_task(
            self._timeout_deny(
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                key=key,
                cancelled=cancelled,
            ),
            name=f"team-approval-timeout:{tool_call_id}",
        )
        self._timeout_tasks[tool_call_id] = task

        def _clear(done: asyncio.Task[None], *, call_id: str = tool_call_id) -> None:
            current = self._timeout_tasks.get(call_id)
            if current is done:
                self._timeout_tasks.pop(call_id, None)

        task.add_done_callback(_clear)

    async def _timeout_deny(
        self,
        *,
        tool_call_id: str,
        tool_name: str,
        key: tuple[str, str, str],
        cancelled: asyncio.Event,
    ) -> None:
        """Wait for timeout (or cancel), then inject approve_tool(false)."""
        member_name = self._message_manager.member_name
        try:
            try:
                await asyncio.wait_for(cancelled.wait(), timeout=self._timeout_seconds)
                team_logger.info(
                    "[TeamPermission] approval.timeout_cancelled tool=%s "
                    "tool_call_id=%s member=%s",
                    tool_name,
                    tool_call_id,
                    member_name,
                )
                return
            except asyncio.TimeoutError:
                pass  # leader never resolved — fall through to system DENY

            team_logger.warning(
                "[TeamPermission] approval.timeout_deny tool=%s tool_call_id=%s "
                "member=%s timeout=%.0fs",
                tool_name,
                tool_call_id,
                member_name,
                self._timeout_seconds,
            )
            await self._deliver_system_deny(
                tool_call_id=tool_call_id,
                tool_name=tool_name,
            )
        finally:
            current = self._PENDING_TIMEOUTS.get(key)
            if current is cancelled:
                self._PENDING_TIMEOUTS.pop(key, None)

    async def _deliver_system_deny(
        self,
        *,
        tool_call_id: str,
        tool_name: str,
    ) -> None:
        """Inject the same deny resume path as ``TeamBackend.approve_tool(false)``."""
        member_name = self._message_manager.member_name
        feedback = TIMEOUT_DENY_FEEDBACK
        approval_payload = json.dumps(
            {
                "type": "tool_approval_result",
                "tool_call_id": tool_call_id,
                "approved": False,
                "feedback": feedback,
                "auto_confirm": False,
                "system_denial": True,
            }
        )
        await self._message_manager.send_message(
            content=approval_payload,
            to_member_name=member_name,
            options=DirectMessageOptions(protocol="json"),
        )

        # Event path: stamp sender as the leader. Timeout runs on the
        # teammate process; kernel._filter_self drops same-sender echoes, so
        # publishing as the local member never resumes the interrupt.
        try:
            event_message = EventMessage.from_event(
                ToolApprovalResultEvent(
                    team_name=self._message_manager.team_name,
                    member_name=member_name,
                    tool_call_id=tool_call_id,
                    approved=False,
                    feedback=feedback,
                    auto_confirm=False,
                    system_denial=True,
                )
            )
            event_message = event_message.model_copy(
                update={"sender_id": self._leader_member_name},
            )
            await self._message_manager.messager.publish(
                topic_id=TeamTopic.TEAM.build(
                    get_session_id(),
                    self._message_manager.team_name,
                ),
                message=event_message,
            )
            team_logger.info(
                "[TeamPermission] approval.timeout_event_sent tool_call_id=%s "
                "member=%s",
                tool_call_id,
                member_name,
            )
        except Exception as exc:
            team_logger.error(
                "[TeamPermission] approval.timeout_event_failed tool_call_id=%s "
                "member=%s err=%s",
                tool_call_id,
                member_name,
                exc,
            )

        # Notify leader so the missed approve_tool is visible in mailbox.
        notify = (
            f"System auto-denied teammate tool approval after "
            f"{self._timeout_seconds:.0f}s timeout.\n"
            f"Member: {member_name}\n"
            f"Tool call ID: {tool_call_id}\n"
            f"Tool: {tool_name}\n"
            f"The teammate received approve_tool(approved=false) equivalent "
            f"({feedback}).\n"
        )
        try:
            await self._message_manager.send_message(
                content=notify,
                to_member_name=self._leader_member_name,
            )
        except Exception as exc:
            team_logger.error(
                "[TeamPermission] approval.timeout_leader_notify_failed "
                "tool_call_id=%s err=%s",
                tool_call_id,
                exc,
            )


class TeamPermissionRail(PermissionInterruptRail):
    """Team-mode permission rail — same logic as ``PermissionInterruptRail``
    but with leader-mediated ASK resolution and session-scoped auto-confirm.

    Key overrides:
    - ``_persist_allow_always()`` → ``False``: leader approvals are
      session-scoped; skip disk persistence entirely.
    - ``parse_confirm_payload()`` → ``TeamPermissionConfirmResponse`` with
      ``decided_by="leader"`` automatically set.
    """

    def _persist_allow_always(
        self,
        normalized_name: str,
        tool_args: dict,
        ask_accesses: list[tuple[str, str]] | None = None,
    ) -> bool:
        """Leader approvals are session-scoped; never persist to disk."""
        return False

    @staticmethod
    def parse_confirm_payload(
        user_input: Any,
    ) -> Optional[TeamPermissionConfirmResponse]:
        """Parse confirmation payload and automatically set ``decided_by="leader"``.

        Mirrors ``PermissionInterruptRail.parse_confirm_payload`` but returns
        ``TeamPermissionConfirmResponse`` with ``decided_by="leader"`` instead
        of the base ``PermissionConfirmResponse``.
        """
        if isinstance(user_input, TeamPermissionConfirmResponse):
            # Already a team response — preserve existing decided_by if set.
            if user_input.decided_by is None:
                return TeamPermissionConfirmResponse(
                    approved=user_input.approved,
                    feedback=user_input.feedback,
                    auto_confirm=user_input.auto_confirm,
                    system_denial=user_input.system_denial,
                    decided_by="leader",
                )
            return user_input

        if isinstance(user_input, PermissionConfirmResponse):
            return TeamPermissionConfirmResponse(
                approved=user_input.approved,
                feedback=user_input.feedback,
                auto_confirm=user_input.auto_confirm,
                system_denial=user_input.system_denial,
                decided_by="leader",
            )

        # Parse from raw ConfirmPayload or dict — same as base class but
        # wrap result in TeamPermissionConfirmResponse.
        if isinstance(user_input, TeamConfirmPayload):
            return TeamPermissionConfirmResponse(
                approved=user_input.approved,
                feedback=user_input.feedback,
                auto_confirm=user_input.auto_confirm,
                system_denial=user_input.system_denial,
                decided_by="leader",
            )

        if isinstance(user_input, ConfirmPayload):
            return TeamPermissionConfirmResponse(
                approved=user_input.approved,
                feedback=user_input.feedback,
                auto_confirm=user_input.auto_confirm,
                system_denial=user_input.system_denial,
                decided_by="leader",
            )

        if isinstance(user_input, dict):
            try:
                payload = TeamConfirmPayload.model_validate(user_input)
            except Exception:
                try:
                    payload = ConfirmPayload.model_validate(user_input)
                except Exception:
                    return None
            return TeamPermissionConfirmResponse(
                approved=payload.approved,
                feedback=payload.feedback,
                auto_confirm=payload.auto_confirm,
                system_denial=payload.system_denial,
                decided_by="leader",
            )

        if isinstance(user_input, str):
            try:
                raw_payload = json.loads(user_input)
            except Exception:
                return None
            if not isinstance(raw_payload, dict):
                return None
            return TeamPermissionRail.parse_confirm_payload(raw_payload)

        return None


__all__ = [
    "DEFAULT_TEAM_APPROVAL_TIMEOUT_SECONDS",
    "TIMEOUT_DENY_FEEDBACK",
    "TeamPermissionRail",
    "TeamApprovalOrchestrator",
]
