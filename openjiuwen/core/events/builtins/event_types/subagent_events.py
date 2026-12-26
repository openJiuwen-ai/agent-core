# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Independent disposal and registration requests for a host's sub-agent roster."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from openjiuwen.core.events.event_next import EventNext
from openjiuwen.core.events.ops import EventHandlerOps
from openjiuwen.core.events.ops_impl.common import no_match_pattern
from openjiuwen.core.events.types import Event

if TYPE_CHECKING:
    from openjiuwen.core.events.bus import ExtensionEventBus
    from openjiuwen.harness.schema.deep_agent_spec import SubAgentSpec

SUBAGENT_DISPOSE = "subagent.dispose"
SUBAGENT_REGISTER = "subagent.register"


@dataclass(frozen=True, slots=True)
class SubagentDisposeInput:
    """Names of the host's removable presets before any builder runs."""

    language: str
    names: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SubagentDisposeOutput:
    """Preset names to remove before registration."""

    names: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class SubagentRegisterInput:
    """Names still occupied after applying the requested disposals."""

    language: str
    names: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SubagentRegisterOutput:
    """Sub-agents to add to the remaining roster."""

    specs: tuple[SubAgentSpec, ...] = ()


def _valid_names(names: object) -> bool:
    return (
        isinstance(names, (tuple, frozenset))
        and all(isinstance(name, str) and name for name in names)
        and len(names) == len(set(names))
    )


def _valid_input(value: SubagentDisposeInput | SubagentRegisterInput) -> bool:
    return isinstance(value.language, str) and isinstance(value.names, tuple) and _valid_names(value.names)


def _valid_disposals(value: object) -> bool:
    return (
        isinstance(value, SubagentDisposeOutput)
        and isinstance(value.names, frozenset)
        and _valid_names(value.names)
    )


def _valid_registrations(value: object) -> bool:
    from openjiuwen.harness.schema.deep_agent_spec import SubAgentSpec

    return (
        isinstance(value, SubagentRegisterOutput)
        and isinstance(value.specs, tuple)
        and all(isinstance(spec, SubAgentSpec) for spec in value.specs)
        and _valid_names(tuple(spec.agent_card.name for spec in value.specs))
    )


async def _dispose(event: Event, ops: EventHandlerOps | None, event_next: EventNext) -> SubagentDisposeOutput:
    return SubagentDisposeOutput()


async def _register(event: Event, ops: EventHandlerOps | None, event_next: EventNext) -> SubagentRegisterOutput:
    return SubagentRegisterOutput()


def register(bus: ExtensionEventBus) -> None:
    """Register both event types. An empty handler chain contributes no changes."""
    bus.register_event_type(
        SUBAGENT_DISPOSE,
        no_match_pattern,
        _dispose,
        input_validator=lambda value: isinstance(value, SubagentDisposeInput) and _valid_input(value),
        output_validator=_valid_disposals,
    )
    bus.register_event_type(
        SUBAGENT_REGISTER,
        no_match_pattern,
        _register,
        input_validator=lambda value: isinstance(value, SubagentRegisterInput) and _valid_input(value),
        output_validator=_valid_registrations,
    )
