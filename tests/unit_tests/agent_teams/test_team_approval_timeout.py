# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for TeamApprovalOrchestrator approval-wait timeout DENY."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from openjiuwen.agent_teams.rails.confirm_payload import TeamConfirmPayload, TeamPermissionConfirmResponse
from openjiuwen.agent_teams.rails.team_permission_rail import (
    TIMEOUT_DENY_FEEDBACK,
    TeamApprovalOrchestrator,
    TeamPermissionRail,
)
from openjiuwen.agent_teams.schema.events import ToolApprovalResultEvent
from openjiuwen.agent_teams.tools.message_manager import DirectMessageOptions
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.harness.rails.interrupt.confirm_rail import ConfirmPayload
from openjiuwen.harness.rails.interrupt.interrupt_base import RejectResult
from openjiuwen.harness.security.models import PermissionConfirmResponse


def _make_request(*, tool_call_id: str = "call_timeout_1", tool_name: str = "bash") -> Any:
    tool_call = SimpleNamespace(id=tool_call_id, name=tool_name, arguments="{}")
    result = SimpleNamespace(matched_rule="ask_bash")
    # Duck-typed stand-in for PermissionConfirmationRequest (avoids agent_shield import).
    return SimpleNamespace(
        ctx=None,
        tool_call=tool_call,
        result=result,
        auto_confirm_key="",
    )


def _make_orchestrator(*, timeout_seconds: float = 0.05) -> tuple[TeamApprovalOrchestrator, MagicMock]:
    messager = MagicMock()
    messager.publish = AsyncMock()
    message_manager = MagicMock()
    message_manager.team_name = "team_t"
    message_manager.member_name = "worker_a"
    message_manager.messager = messager
    message_manager.send_message = AsyncMock(return_value="msg_ask_1")
    orchestrator = TeamApprovalOrchestrator(
        message_manager=message_manager,
        leader_member_name="leader",
        timeout_seconds=timeout_seconds,
    )
    return orchestrator, message_manager


@pytest.mark.asyncio
async def test_ask_message_requires_approve_tool_wording() -> None:
    orchestrator, message_manager = _make_orchestrator(timeout_seconds=0)
    result = await orchestrator.handle_approval_request(_make_request())
    assert result == "interrupt"
    content = message_manager.send_message.await_args.kwargs["content"]
    assert "REQUIRED: call approve_tool(" in content
    assert "send_message does NOT unblock the teammate" in content
    assert "tool_call_id='call_timeout_1'" in content


@pytest.mark.asyncio
async def test_timeout_delivers_approve_tool_false_equivalent() -> None:
    orchestrator, message_manager = _make_orchestrator(timeout_seconds=0.05)
    result = await orchestrator.handle_approval_request(_make_request())
    assert result == "interrupt"

    await asyncio.sleep(0.15)

    # ask to leader + deny json to self + leader notify
    assert message_manager.send_message.await_count >= 3
    deny_call = None
    notify_call = None
    for call in message_manager.send_message.await_args_list[1:]:
        kwargs = call.kwargs
        if kwargs.get("options") and getattr(kwargs["options"], "protocol", None) == "json":
            deny_call = kwargs
        elif kwargs.get("to_member_name") == "leader" and "auto-denied" in kwargs.get("content", ""):
            notify_call = kwargs

    assert deny_call is not None
    assert deny_call["to_member_name"] == "worker_a"
    assert isinstance(deny_call["options"], DirectMessageOptions)
    payload = json.loads(deny_call["content"])
    assert payload == {
        "type": "tool_approval_result",
        "tool_call_id": "call_timeout_1",
        "approved": False,
        "feedback": TIMEOUT_DENY_FEEDBACK,
        "system_denial": True,
        "auto_confirm": False,
    }

    assert notify_call is not None
    assert "call_timeout_1" in notify_call["content"]

    messager = message_manager.messager
    messager.publish.assert_awaited()
    published = messager.publish.await_args.kwargs["message"]
    # Must not self-filter: timeout runs on the teammate process.
    assert published.sender_id == "leader"
    event = published.get_payload()
    assert isinstance(event, ToolApprovalResultEvent)
    assert event.tool_call_id == "call_timeout_1"
    assert event.approved is False
    assert event.feedback == TIMEOUT_DENY_FEEDBACK
    assert event.system_denial is True


@pytest.mark.parametrize("response_type", [
    TeamPermissionConfirmResponse, PermissionConfirmResponse, TeamConfirmPayload, ConfirmPayload,
])
def test_team_parse_preserves_system_denial(response_type):
    response = response_type(approved=False, system_denial=True)
    assert TeamPermissionRail.parse_confirm_payload(response).system_denial is True


@pytest.mark.asyncio
@pytest.mark.parametrize("system_denial", [True, False, None])
async def test_team_rejection_source_is_independent_of_feedback(system_denial):
    answer = {"approved": False, "feedback": TIMEOUT_DENY_FEEDBACK}
    if system_denial is not None:
        answer["system_denial"] = system_denial
    call = ToolCall(id="call-1", type="function", name="bash", arguments="{}")
    decision = await TeamPermissionRail().resolve_interrupt(
        ctx=MagicMock(), tool_call=call, user_input=answer, auto_confirm_config={},
    )
    assert isinstance(decision, RejectResult)
    assert decision.user_rejected is (not system_denial)
    assert decision.tool_result == TIMEOUT_DENY_FEEDBACK


@pytest.mark.asyncio
async def test_mark_resolved_cancels_timeout_deny() -> None:
    orchestrator, message_manager = _make_orchestrator(timeout_seconds=0.2)
    await orchestrator.handle_approval_request(_make_request())
    # Only the initial ASK should have been sent so far.
    assert message_manager.send_message.await_count == 1

    TeamApprovalOrchestrator.mark_resolved("team_t", "worker_a", "call_timeout_1")
    await asyncio.sleep(0.35)

    # No deny json / leader notify after cancel.
    assert message_manager.send_message.await_count == 1
    message_manager.messager.publish.assert_not_awaited()


@pytest.mark.asyncio
async def test_timeout_disabled_when_seconds_non_positive() -> None:
    orchestrator, message_manager = _make_orchestrator(timeout_seconds=0)
    await orchestrator.handle_approval_request(_make_request())
    await asyncio.sleep(0.05)
    assert message_manager.send_message.await_count == 1
    message_manager.messager.publish.assert_not_awaited()
