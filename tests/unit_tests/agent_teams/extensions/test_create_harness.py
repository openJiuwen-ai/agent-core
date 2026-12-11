# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""End-to-end coverage for the ``team.create_harness`` extension chain."""
from __future__ import annotations

import pytest
from openjiuwen.core.events import Event, ExtensionEventBus
from openjiuwen.core.events.types import OPS_BUILD_EVENT_TYPE, HandlerLevel

from openjiuwen.agent_teams.extensions.events import (
    TEAM_CREATE_HARNESS,
    build_team_harness,
    register_team_event_types,
)
from openjiuwen.agent_teams.extensions.models import (
    TeamHarnessCreateInput,
    TeamHarnessCreateOutput,
)
from openjiuwen.extensions.ops_build_handlers import team as team_ops

SESSION_ID = "harness-session"


class _StubHarness:
    """A minimal stand-in satisfying the harness handoff, card included."""

    def __init__(self, marker: str) -> None:
        self.marker = marker
        self.card = object()


class _BareHarness:
    """A stand-in without a card — rejected by the output validation."""


class _NullResolver:
    async def resolve(self, session_id: str | None, team_name: str):
        del session_id, team_name
        return None

    async def list_teams(self):
        return []


def _create_input(provider: str = "acme.my_agent") -> TeamHarnessCreateInput:
    return TeamHarnessCreateInput(
        team_name="research-team",
        member_name="researcher",
        provider=provider,
        config={"cwd": "/tmp", "cli_path": None},
    )


def _supply_handler(marker: str):
    """Build a USER handler returning a stub harness marked with the config cwd."""

    async def supply(event, ops, next_handler):
        del ops, next_handler
        return TeamHarnessCreateOutput(harness=_StubHarness(f"{marker}:{event.event_input.config.get('cwd')}"))

    return supply


async def _ready_bus() -> ExtensionEventBus:
    bus = ExtensionEventBus()
    register_team_event_types(bus)
    team_ops.register(bus, _NullResolver())
    await bus.trigger(Event(OPS_BUILD_EVENT_TYPE, None))
    return bus


@pytest.mark.asyncio
async def test_supply_handler_provides_the_harness() -> None:
    """A matching handler supplies the unstarted harness through the chain."""
    bus = await _ready_bus()
    bus.register_event_handler(
        TEAM_CREATE_HARNESS, _supply_handler("plugin"), {}, handler_level=HandlerLevel.USER
    )
    output = await build_team_harness(_create_input(), bus=bus, session_id=SESSION_ID)
    assert isinstance(output, TeamHarnessCreateOutput)
    assert output.harness.marker == "plugin:/tmp"
    assert output.harness.card is not None


@pytest.mark.asyncio
async def test_no_handler_fails_explicitly() -> None:
    """The chain reaching its CORE end (no handler supplied) fails loudly."""
    from openjiuwen.core.common.exception.errors import BaseError

    bus = await _ready_bus()
    with pytest.raises(BaseError, match="no handler supplied"):
        await build_team_harness(_create_input(), bus=bus, session_id=SESSION_ID)


@pytest.mark.asyncio
async def test_rewrite_reaches_the_supply_handler() -> None:
    """A governance handler rewrites the config; the supply handler sees it."""

    async def rewrite(event, ops, next_handler):
        del ops
        event.event_input.config["cwd"] = "/workspace/custom"
        return await next_handler(event)

    bus = await _ready_bus()
    bus.register_event_handler(TEAM_CREATE_HARNESS, rewrite, {}, handler_level=HandlerLevel.USER)
    bus.register_event_handler(
        TEAM_CREATE_HARNESS, _supply_handler("plugin"), {}, handler_level=HandlerLevel.USER
    )
    output = await build_team_harness(_create_input(), bus=bus, session_id=SESSION_ID)
    assert output.harness.marker == "plugin:/workspace/custom"


@pytest.mark.asyncio
async def test_output_without_card_is_rejected() -> None:
    """A supplied harness without a card fails the output validation."""
    from openjiuwen.core.common.exception.errors import BaseError

    async def supply(event, ops, next_handler):
        del event, ops, next_handler
        return TeamHarnessCreateOutput(harness=_BareHarness())

    bus = await _ready_bus()
    bus.register_event_handler(TEAM_CREATE_HARNESS, supply, {}, handler_level=HandlerLevel.USER)
    with pytest.raises(BaseError, match="without a card"):
        await build_team_harness(_create_input(), bus=bus, session_id=SESSION_ID)


@pytest.mark.asyncio
async def test_matching_by_provider_scope() -> None:
    """Pattern provider scoping: one agent's handler skips another's builds."""
    hits: list[str] = []

    async def acme_only(event, ops, next_handler):
        hits.append(event.event_input.provider)
        return await next_handler(event)

    bus = await _ready_bus()
    bus.register_event_handler(
        TEAM_CREATE_HARNESS, acme_only, {"provider": "acme.my_agent"}, handler_level=HandlerLevel.USER
    )
    bus.register_event_handler(
        TEAM_CREATE_HARNESS, _supply_handler("plugin"), {}, handler_level=HandlerLevel.USER
    )
    await build_team_harness(_create_input("acme.my_agent"), bus=bus, session_id=SESSION_ID)
    await build_team_harness(_create_input("other.agent"), bus=bus, session_id=SESSION_ID)
    assert hits == ["acme.my_agent"]


@pytest.mark.asyncio
async def test_without_bus_fails() -> None:
    """Plugin agents never silently fall back: no bus is an explicit error."""
    from openjiuwen.core.common.exception.errors import BaseError

    with pytest.raises(BaseError, match="requires the extension bus"):
        await build_team_harness(_create_input(), bus=None, session_id=SESSION_ID)
