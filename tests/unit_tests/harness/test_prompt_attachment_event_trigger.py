# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""The local final-window projection runs ``prompt.attachment`` once per change."""

from __future__ import annotations

import pytest

from openjiuwen.core.context_engine.base import ContextWindow
from openjiuwen.core.events import (
    OPS_BUILD_EVENT_TYPE,
    Event,
    EventHandlerOps,
    EventNext,
    ExtensionEventBus,
)
from openjiuwen.core.events.builtins.event_types.prompt_attachment import (
    PROMPT_ATTACHMENT,
    PromptAttachmentOutput,
)
from openjiuwen.core.events.types import HandlerLevel
from openjiuwen.core.foundation.llm import UserMessage
from openjiuwen.harness.prompts.prompt_attachment_manager import PromptAttachmentManager


@pytest.mark.asyncio
async def test_prompt_attachment_event_rewrites_and_is_cached_per_change() -> None:
    calls: list[object] = []

    async def rewrite(event: Event, ops: EventHandlerOps | None, event_next: EventNext) -> object:
        del ops, event_next
        calls.append(event.event_input)
        return PromptAttachmentOutput(text=f"rewritten: {event.event_input.text}")

    bus = ExtensionEventBus()
    await bus.trigger(Event(OPS_BUILD_EVENT_TYPE, None))
    bus.register_event_handler(PROMPT_ATTACHMENT, rewrite, {}, HandlerLevel.USER)
    manager = PromptAttachmentManager(event_bus=bus)
    await manager.add_section(
        session_id="session-1",
        section="memory",
        content="remember this",
        kind="memory",
        source="unit-test",
    )
    mutator = manager.make_window_mutator("session-1", agent_id="agent-1")

    first = await mutator(None, ContextWindow(context_messages=[]))
    second = await mutator(None, ContextWindow(context_messages=[]))

    assert len(calls) == 1
    event_input = calls[0]
    assert event_input.origin == {"kind": "engine"}
    assert event_input.agent_id == "agent-1"
    assert event_input.detail["section"] == "memory"
    for window in (first, second):
        assert len(window.context_messages) == 1
        message = window.context_messages[0]
        assert isinstance(message, UserMessage)
        assert "rewritten: remember this" in message.content
