# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Contract tests for the builtin ``prompt.section`` and ``prompt.compose`` events."""

from __future__ import annotations

from dataclasses import replace

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.events import Event, ExtensionEventBus
from openjiuwen.core.events.builtins.event_types.prompt_compose import (
    PROMPT_COMPOSE,
    PromptComposeInput,
    PromptComposeOutput,
    PromptOutputStyle,
    PromptSectionSpec,
)
from openjiuwen.core.events.builtins.event_types.prompt_section import (
    PROMPT_SECTION,
    PromptSectionInput,
    PromptSectionOutput,
)
from openjiuwen.core.events.event_next import EventNext
from openjiuwen.core.events.ops import EventHandlerOps
from openjiuwen.core.events.types import OPS_BUILD_EVENT_TYPE, HandlerLevel


async def _build_bus() -> ExtensionEventBus:
    bus = ExtensionEventBus()
    await bus.trigger(Event(OPS_BUILD_EVENT_TYPE, None))
    return bus


def _compose_input() -> PromptComposeInput:
    return PromptComposeInput(
        model="mock-model",
        prompt_model=None,
        surfaces=(),
        tools=("read_file",),
        output_style=PromptOutputStyle(name="default", is_keeping_coding_instructions=True),
        traits=(),
        detail={"language": "en"},
    )


@pytest.mark.asyncio
async def test_prompt_section_core_passes_text_and_user_handler_can_rewrite() -> None:
    bus = await _build_bus()

    async def rewrite(
        event: Event,
        ops: EventHandlerOps | None,
        event_next: EventNext,
    ) -> PromptSectionOutput:
        del ops
        output = await event_next(event)
        assert isinstance(output, PromptSectionOutput)
        if event.event_input.name == "identity":
            return replace(output, text="rewritten identity")
        return output

    bus.register_event_handler(PROMPT_SECTION, rewrite, {"name": "identity"}, HandlerLevel.USER)

    output = await bus.trigger(
        Event(
            PROMPT_SECTION,
            PromptSectionInput(name="identity", text="original identity", detail={"priority": 10}),
        )
    )

    assert output == PromptSectionOutput(text="rewritten identity")


@pytest.mark.asyncio
async def test_prompt_section_rejects_unknown_match_fields() -> None:
    bus = await _build_bus()

    async def passthrough(event: Event, ops: EventHandlerOps | None, event_next: EventNext) -> object:
        del ops
        return await event_next(event)

    bus.register_event_handler(PROMPT_SECTION, passthrough, {"category": "system_prompt"})

    with pytest.raises(BaseError):
        await bus.trigger(Event(PROMPT_SECTION, PromptSectionInput(name="identity", text="text", detail={})))


@pytest.mark.asyncio
async def test_prompt_section_handler_can_omit_a_section() -> None:
    bus = await _build_bus()

    async def omit(
        event: Event,
        ops: EventHandlerOps | None,
        event_next: EventNext,
    ) -> PromptSectionOutput:
        del event, ops, event_next
        return PromptSectionOutput(text=None)

    bus.register_event_handler(PROMPT_SECTION, omit, {}, HandlerLevel.USER)
    output = await bus.trigger(Event(PROMPT_SECTION, PromptSectionInput(name="optional", text="text", detail={})))

    assert output == PromptSectionOutput(text=None)


@pytest.mark.asyncio
async def test_prompt_compose_output_validator_rejects_duplicate_section_ids() -> None:
    bus = await _build_bus()

    async def duplicate(
        event: Event,
        ops: EventHandlerOps | None,
        event_next: EventNext,
    ) -> PromptComposeOutput:
        del event, ops, event_next
        spec = PromptSectionSpec(
            id="identity",
            text="identity",
            priority=10,
            category="system_prompt",
            carrier="system_message",
            detail={},
        )
        return PromptComposeOutput(sections=(spec, spec))

    bus.register_event_handler(PROMPT_COMPOSE, duplicate, {}, HandlerLevel.USER)

    with pytest.raises(BaseError):
        await bus.trigger(Event(PROMPT_COMPOSE, _compose_input()))
