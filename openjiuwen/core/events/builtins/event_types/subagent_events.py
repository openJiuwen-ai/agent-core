# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Two independent edits of a host-owned roster of sub-agent declarations."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass
from typing import TYPE_CHECKING

from openjiuwen.core.events.event_next import EventNext
from openjiuwen.core.events.ops import EventHandlerOps
from openjiuwen.core.events.ops_impl.common import no_match_pattern
from openjiuwen.core.events.protocol import EventHandler
from openjiuwen.core.events.types import Event, HandlerLevel

if TYPE_CHECKING:
    from openjiuwen.core.events.bus import ExtensionEventBus
    from openjiuwen.harness.schema.deep_agent_spec import SubAgentSpec

SUBAGENT_DISPOSE = "subagent.dispose"
SUBAGENT_REGISTER = "subagent.register"


@dataclass(frozen=True, slots=True)
class SubagentDisposeInput:
    """The preset list is declared lazily by CORE."""

    language: str


@dataclass(frozen=True, slots=True)
class SubagentRegisterInput:
    """Occupied and reserved names after disposal."""

    language: str
    names: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SubagentOutput:
    """Mutable roster returned by next_handler for both events."""

    subagents: list[SubAgentSpec]


def valid_names(names: tuple[str, ...]) -> bool:
    """Require non-blank, distinct names within one roster."""
    return all(isinstance(name, str) and name.strip() for name in names) and len(names) == len(set(names))


@dataclass(slots=True)
class SubagentRequest:
    """Private state of a single trigger. Never expose the fallback list to a handler."""

    input: SubagentDisposeInput | SubagentRegisterInput
    initial: tuple[SubAgentSpec, ...] | None = None
    load_initial: Callable[[], Awaitable[tuple[SubAgentSpec, ...]]] | None = None
    output: SubagentOutput | None = None

    async def initial_specs(self) -> tuple[SubAgentSpec, ...]:
        """Declare the roster at most once, including on failure."""
        if self.initial is None:
            load, self.load_initial = self.load_initial, None
            if load is None:
                raise RuntimeError("Missing subagent roster")
            self.initial = await load()
        return self.initial


async def _start(event: Event, ops: EventHandlerOps, event_next: EventNext) -> SubagentOutput:
    request = ops.trigger_context
    if not isinstance(request, SubagentRequest) or request.input != event.event_input or request.output is not None:
        raise ValueError("Invalid or repeated subagent event")
    initial = await request.initial_specs()
    if not valid_names(tuple(spec.agent_card.name for spec in initial)):
        raise ValueError("Invalid initial subagent names")
    request.output = SubagentOutput(deepcopy(list(initial)))
    return request.output


def isolate_subagent_handler(handler: EventHandler, level: HandlerLevel) -> EventHandler:
    """Only commit a successful edit. The bus reuses downstream output on errors."""
    async def run(event: Event, ops: EventHandlerOps, next_handler: EventNext) -> SubagentOutput:
        from openjiuwen.harness.subagent_compose import validate_subagent_edit

        downstream = draft = None

        async def forward(forwarded: Event, target: HandlerLevel | None) -> SubagentOutput:
            nonlocal downstream, draft
            if downstream is not None or forwarded.event_input != event.event_input:
                raise ValueError("Expected the original subagent event exactly once")
            downstream = await next_handler(forwarded) if target is None else await next_handler.to(forwarded, target)
            draft = SubagentOutput(deepcopy(downstream.subagents))
            return draft

        with EventNext(event.event_type, level, forward) as event_next:
            result = await handler(event, ops, event_next)
        if draft is None or result is not draft:
            raise ValueError("Return the subagent output supplied by next_handler")
        accepted = await validate_subagent_edit(event, ops, downstream.subagents, draft.subagents)
        downstream.subagents[:] = accepted
        return downstream

    return run


def _valid_registration(value: object) -> bool:
    return (
        isinstance(value, SubagentRegisterInput)
        and isinstance(value.language, str)
        and isinstance(value.names, tuple)
        and valid_names(value.names)
    )


def register(bus: ExtensionEventBus) -> None:
    """Apply edit isolation only to the two roster events."""
    bus.register_event_type(
        SUBAGENT_DISPOSE, no_match_pattern, _start,
        input_validator=lambda v: isinstance(v, SubagentDisposeInput) and isinstance(v.language, str),
        output_validator=lambda v: isinstance(v, SubagentOutput),
    )
    bus.register_event_type(
        SUBAGENT_REGISTER, no_match_pattern, _start,
        input_validator=_valid_registration,
        output_validator=lambda v: isinstance(v, SubagentOutput),
    )
