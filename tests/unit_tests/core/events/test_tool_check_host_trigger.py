# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Local 0.1.16 admission hook for the public ``tool.check`` event."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from openjiuwen.core.events import (
    OPS_BUILD_EVENT_TYPE,
    Event,
    EventHandlerOps,
    EventNext,
    ExtensionEventBus,
)
from openjiuwen.core.events.builtins.event_types.tool_check import (
    TOOL_CHECK,
    ToolCheckOutput,
)
from openjiuwen.core.events.types import HandlerLevel
from openjiuwen.core.foundation.llm import ToolCall
from openjiuwen.core.runner import Runner
from openjiuwen.core.single_agent.ability_manager import AbilityManager
from openjiuwen.core.single_agent.interrupt.exception import ToolInterruptException
from openjiuwen.core.single_agent.interrupt.state import RESUME_USER_INPUT_KEY
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, ToolCallInputs


def _tool_call() -> ToolCall:
    return ToolCall(id="call-1", type="function", name="bash", arguments='{"command":"ls"}')


def _context(*, extra: dict | None = None) -> AgentCallbackContext:
    return AgentCallbackContext(
        agent=SimpleNamespace(card=SimpleNamespace(id="agent-1")),
        session=None,
        extra={} if extra is None else extra,
    )


async def _bus(handler) -> ExtensionEventBus:
    bus = ExtensionEventBus()
    await bus.trigger(Event(OPS_BUILD_EVENT_TYPE, None))
    bus.register_event_handler(TOOL_CHECK, handler, {}, HandlerLevel.USER)
    return bus


@pytest.mark.asyncio
async def test_tool_check_event_denies_before_host_rails() -> None:
    async def deny(event: Event, ops: EventHandlerOps | None, event_next: EventNext) -> object:
        del event, ops, event_next
        return ToolCheckOutput(decision="deny", reason="blocked by policy")

    bus = await _bus(deny)
    previous = Runner.get_extension_bus()
    Runner.set_extension_bus(bus)
    try:
        denied = await AbilityManager._check_tool_call(_context(), _tool_call())
    finally:
        Runner.set_extension_bus(previous)

    assert denied == "[PERMISSION_DENIED] blocked by policy"


@pytest.mark.asyncio
async def test_tool_check_event_ask_creates_a_local_tool_interrupt() -> None:
    async def ask(event: Event, ops: EventHandlerOps | None, event_next: EventNext) -> object:
        del event, ops, event_next
        return ToolCheckOutput(decision="ask", reason="confirm it")

    bus = await _bus(ask)
    previous = Runner.get_extension_bus()
    Runner.set_extension_bus(bus)
    try:
        with pytest.raises(ToolInterruptException) as raised:
            await AbilityManager._check_tool_call(_context(), _tool_call())
    finally:
        Runner.set_extension_bus(previous)

    assert raised.value.request.message == "confirm it"
    assert raised.value.request.metadata["approval_owner"] == "extension.tool_check"


@pytest.mark.asyncio
async def test_mixed_resume_routes_only_host_denial_to_rails():
    from openjiuwen.core.foundation.llm import AssistantMessage
    from openjiuwen.core.session import InteractiveInput
    from openjiuwen.core.single_agent.interrupt.handler import ResumeContext, ToolInterruptHandler
    from openjiuwen.core.single_agent.interrupt.response import InterruptRequest
    from openjiuwen.core.single_agent.interrupt.state import (
        RESUME_PERMISSION_CALL_IDS, ToolInterruptionState, ToolInterruptEntry,
    )

    entries = {}
    answers = InteractiveInput()
    for key, owner in (("host", "permission_rail"), ("ext", "extension.tool_check"), ("legacy", None)):
        call = _tool_call().model_copy(update={"id": key})
        request = InterruptRequest(metadata={"approval_owner": owner} if owner else {})
        entries[key] = ToolInterruptEntry(tool_call=call, interrupt_requests={key: request})
        answers.update(key, {"approved": False, "feedback": "denied"})
    state = ToolInterruptionState(ai_message=AssistantMessage(content=""), iteration=0, interrupted_tools=entries)
    ctx = _context()

    async def replay(parent, calls, session, context):
        for call in calls:
            local = _context(extra=parent.extra)
            denial = await AbilityManager._check_tool_call(local, call)
            if call.id == "host":
                assert denial is None
                assert local.tool_skipped  # No rail installed: still fail closed.
            else:
                assert denial == "[PERMISSION_DENIED] denied"
        return []

    await ToolInterruptHandler(None).handle_resume(
        ResumeContext(state, answers, ctx, None, execute_tool_call=replay)
    )
    assert RESUME_PERMISSION_CALL_IDS not in ctx.extra


@pytest.mark.asyncio
async def test_tool_check_resume_answer_is_consumed_without_retriggering() -> None:
    calls = 0

    async def handler(event: Event, ops: EventHandlerOps | None, event_next: EventNext) -> object:
        nonlocal calls
        del event, ops, event_next
        calls += 1
        return ToolCheckOutput(decision="deny", reason="must not run")

    bus = await _bus(handler)
    previous = Runner.get_extension_bus()
    Runner.set_extension_bus(bus)
    ctx = _context(extra={RESUME_USER_INPUT_KEY: {"call-1": {"approved": True}}})
    try:
        result = await AbilityManager._check_tool_call(ctx, _tool_call())
    finally:
        Runner.set_extension_bus(previous)

    assert result is None
    assert calls == 0


@pytest.mark.asyncio
async def test_tool_check_deny_records_error_message_and_context() -> None:
    async def deny(event: Event, ops: EventHandlerOps | None, event_next: EventNext) -> object:
        del event, ops, event_next
        return ToolCheckOutput(decision="deny", reason="blocked by policy")

    bus = await _bus(deny)
    previous = Runner.get_extension_bus()
    Runner.set_extension_bus(bus)
    tool_call = _tool_call()
    ctx = AgentCallbackContext(
        agent=SimpleNamespace(card=SimpleNamespace(id="agent-1")),
        inputs=ToolCallInputs(
            tool_call=tool_call,
            tool_name=tool_call.name,
            tool_args=tool_call.arguments,
        ),
        session=None,
    )
    manager = AbilityManager(owner_id="test")
    try:
        result, message = await manager._execute_single_with_batch_slot(
            ctx,
            tool_call,
            session=None,
        )
    finally:
        Runner.set_extension_bus(previous)

    assert result == "[PERMISSION_DENIED] blocked by policy"
    assert message.content == result
    assert message.metadata.get("is_error") is True
    assert ctx.inputs.tool_result == result
    assert ctx.inputs.tool_msg is message


@pytest.mark.asyncio
async def test_tool_check_without_bus_allows_the_call() -> None:
    previous = Runner.get_extension_bus()
    Runner.set_extension_bus(None)
    try:
        result = await AbilityManager._check_tool_call(_context(), _tool_call())
    finally:
        Runner.set_extension_bus(previous)

    assert result is None
