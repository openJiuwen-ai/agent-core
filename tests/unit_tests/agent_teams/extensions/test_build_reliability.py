# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""End-to-end coverage for the ``team.build_reliability`` extension chain."""
from __future__ import annotations

from typing import Any

import pytest
from openjiuwen.core.events import Event, ExtensionEventBus, SessionContext
from openjiuwen.core.events.types import OPS_BUILD_EVENT_TYPE, HandlerLevel

from openjiuwen.agent_teams.extensions.events import (
    TEAM_BUILD_RELIABILITY,
    build_team_reliability_factories,
    register_team_event_types,
)
from openjiuwen.agent_teams.extensions.models import (
    TeamReliabilityBuildInput,
    TeamReliabilityBuildOutput,
    TeamReliabilityContext,
    TeamReliabilityFactoryContribution,
)
from openjiuwen.agent_teams.extensions.ops import (
    bind_reliability_context_scope,
    current_reliability_context,
)
from openjiuwen.agent_teams.reliability.signals import Signal, SignalKind
from openjiuwen.agent_teams.schema.team import TeamRole
from openjiuwen.extensions.ops_build_handlers import team as team_ops

from openjiuwen.agent_teams.reliability.config import (
    DetectorsConfig,
    ReliabilityConfig,
    RestartIntensityConfig,
)

SESSION_ID = "reliability-session"


class _StubDetector:
    """A minimal detector satisfying the Detector protocol."""

    def __init__(self, name: str) -> None:
        self._name = name
        self.observed: list[Signal] = []

    @property
    def name(self) -> str:
        return self._name

    def observe(self, signal: Signal) -> None:
        self.observed.append(signal)


def _context(detectors: DetectorsConfig | None = None) -> TeamReliabilityContext:
    return TeamReliabilityContext(
        enabled=True,
        detectors=detectors,
        restart_intensity=RestartIntensityConfig(),
    )


def _build_input(member_name: str = "researcher") -> TeamReliabilityBuildInput:
    return TeamReliabilityBuildInput(
        team_name="research-team",
        role=TeamRole.TEAMMATE,
        member_name=member_name,
    )


async def _ready_bus() -> ExtensionEventBus:
    bus = ExtensionEventBus()
    register_team_event_types(bus)
    team_ops.register(bus, _NullResolver())
    await bus.trigger(Event(OPS_BUILD_EVENT_TYPE, None))
    return bus


class _NullResolver:
    async def resolve(self, session_id: str | None, team_name: str):
        del session_id, team_name
        return None

    async def list_teams(self):
        return []


@pytest.mark.asyncio
async def test_default_factory_set_matches_the_configured_detectors() -> None:
    """No plugin: the CORE wraps the configured detectors one-to-one."""
    bus = await _ready_bus()
    output = await build_team_reliability_factories(
        _build_input(),
        _context(detectors=DetectorsConfig()),
        bus=bus,
        session_id=SESSION_ID,
    )
    default_names = {c.name for c in output.factories}
    from openjiuwen.agent_teams.reliability.factory import build_member_detectors

    configured_names = {d.name for d in build_member_detectors(DetectorsConfig())}
    assert default_names == configured_names
    assert all(callable(c.create) for c in output.factories)


@pytest.mark.asyncio
async def test_no_bus_builds_the_default_set_locally() -> None:
    """Without a bus the entry assembles the default set without triggering."""
    output = await build_team_reliability_factories(
        _build_input(),
        _context(detectors=DetectorsConfig()),
    )
    assert len(output.factories) > 0


@pytest.mark.asyncio
async def test_non_contribution_factory_entries_fail_the_build() -> None:
    """A handler returning bare strings fails with the documented error.

    The bus-level output validator only checks the container type, so the
    entry's per-contribution check is what keeps a sloppy handler from
    crashing the name extraction with a raw ``AttributeError``.
    """
    from openjiuwen.core.common.exception.errors import BaseError

    async def sloppy_plugin(event, ops, next_handler):
        del event, ops, next_handler
        return TeamReliabilityBuildOutput(factories=("not-a-contribution",))

    bus = await _ready_bus()
    bus.register_event_handler(TEAM_BUILD_RELIABILITY, sloppy_plugin, {}, handler_level=HandlerLevel.USER)
    with pytest.raises(BaseError, match="invalid factory contribution"):
        await build_team_reliability_factories(
            _build_input(),
            _context(detectors=DetectorsConfig()),
            bus=bus,
            session_id=SESSION_ID,
        )


def test_reliability_context_isolates_the_spec_config_sections() -> None:
    """The snapshot deep-copies the mutable config sections it is given.

    ``frozen`` only protects field rebinding; without the deep copy a
    handler holding the snapshot could mutate the host's ``spec.reliability``
    through the shared pydantic references — across members and builds.
    """
    from openjiuwen.agent_teams.reliability.config import (
        DetectorsConfig,
        RemediationPolicyConfig,
        RestartIntensityConfig,
    )

    detectors = DetectorsConfig()
    policy = RemediationPolicyConfig()
    restart_intensity = RestartIntensityConfig()
    context = TeamReliabilityContext(
        enabled=True,
        detectors=detectors,
        policy=policy,
        restart_intensity=restart_intensity,
    )

    assert context.detectors is not detectors
    assert context.policy is not policy
    assert context.restart_intensity is not restart_intensity

    # Mutating the snapshot never reaches the host spec's config.
    context.detectors.tool_error.enabled = False
    assert detectors.tool_error.enabled is True


@pytest.mark.asyncio
async def test_plugin_appends_a_contribution() -> None:
    """A USER handler appends its contribution after the default set."""

    async def append_plugin(event, ops, next_handler):
        output = await next_handler(event)
        extra = TeamReliabilityFactoryContribution(
            name="my-plugin.slow_drift",
            create=lambda ctx: _StubDetector("my-plugin.slow_drift"),
        )
        return TeamReliabilityBuildOutput(factories=(*output.factories, extra))

    bus = await _ready_bus()
    bus.register_event_handler(TEAM_BUILD_RELIABILITY, append_plugin, {}, handler_level=HandlerLevel.USER)
    output = await build_team_reliability_factories(
        _build_input(),
        _context(detectors=DetectorsConfig()),
        bus=bus,
        session_id=SESSION_ID,
    )
    names = [c.name for c in output.factories]
    assert names[-1] == "my-plugin.slow_drift"
    assert len(names) == len(set(names))
    # Instantiation through the factory yields the plugin's detector.
    instance = output.factories[-1].create(_detector_ctx())
    assert isinstance(instance, _StubDetector)


@pytest.mark.asyncio
async def test_plugin_short_circuit_replaces_the_set() -> None:
    """A short-circuited handler replaces the whole default set."""

    async def replace_plugin(event, ops, next_handler):
        del event, ops, next_handler
        return TeamReliabilityBuildOutput(
            factories=(
                TeamReliabilityFactoryContribution(
                    name="my-plugin.only",
                    create=lambda ctx: _StubDetector("my-plugin.only"),
                ),
            )
        )

    bus = await _ready_bus()
    bus.register_event_handler(TEAM_BUILD_RELIABILITY, replace_plugin, {}, handler_level=HandlerLevel.USER)
    output = await build_team_reliability_factories(
        _build_input(),
        _context(detectors=DetectorsConfig()),
        bus=bus,
        session_id=SESSION_ID,
    )
    assert [c.name for c in output.factories] == ["my-plugin.only"]


@pytest.mark.asyncio
async def test_duplicate_contribution_names_are_rejected() -> None:
    """Two same-named contributions fail the build loudly."""

    async def duplicate_plugin(event, ops, next_handler):
        output = await next_handler(event)
        extra = TeamReliabilityFactoryContribution(
            name=output.factories[0].name,
            create=lambda ctx: _StubDetector("dup"),
        )
        return TeamReliabilityBuildOutput(factories=(*output.factories, extra))

    bus = await _ready_bus()
    bus.register_event_handler(TEAM_BUILD_RELIABILITY, duplicate_plugin, {}, handler_level=HandlerLevel.USER)
    from openjiuwen.core.common.exception.errors import BaseError

    with pytest.raises(BaseError):
        await build_team_reliability_factories(
            _build_input(),
            _context(detectors=DetectorsConfig()),
            bus=bus,
            session_id=SESSION_ID,
        )


@pytest.mark.asyncio
async def test_core_and_handler_read_one_context_snapshot() -> None:
    """The bound snapshot is readable by both the CORE and the handler."""
    seen: list[TeamReliabilityContext | None] = []

    async def read_context(event, ops, next_handler):
        assert ops is not None
        context = await ops.team.reliability_context()
        seen.append(context)
        return await next_handler(event)

    bus = await _ready_bus()
    bus.register_event_handler(TEAM_BUILD_RELIABILITY, read_context, {}, handler_level=HandlerLevel.USER)
    snapshot = _context(detectors=DetectorsConfig())
    await build_team_reliability_factories(
        _build_input(),
        snapshot,
        bus=bus,
        session_id=SESSION_ID,
    )
    assert seen == [snapshot]
    # Outside a build the binding is gone — the scope restored the outer value.
    assert current_reliability_context() is None


@pytest.mark.asyncio
async def test_core_without_bound_context_raises() -> None:
    """The CORE fails loudly when triggered outside a build entry."""
    bus = ExtensionEventBus()
    register_team_event_types(bus)
    from openjiuwen.core.common.exception.errors import BaseError

    with pytest.raises(BaseError):
        await bus.trigger(Event(TEAM_BUILD_RELIABILITY, _build_input()), SessionContext(session_id=SESSION_ID))


def _detector_ctx() -> Any:
    from openjiuwen.agent_teams.extensions.models import TeamDetectorContext

    return TeamDetectorContext(
        member_name="researcher",
        signal_kinds=frozenset(SignalKind),
    )


@pytest.mark.asyncio
async def test_member_monitor_consumes_plugin_detector_until_unregistered(monkeypatch):
    from openjiuwen.agent_teams.reliability.factory import build_reliability_components
    from openjiuwen.core.runner import Runner

    class Detector(_StubDetector):
        def reset(self):
            self.observed.clear()

    bus = await _ready_bus()
    monkeypatch.setattr(Runner, "get_team_extension_bus", lambda: bus)
    detector = Detector("plugin.counter")

    async def supply(event, ops, next_handler):
        return TeamReliabilityBuildOutput(
            factories=(TeamReliabilityFactoryContribution(name=detector.name, create=lambda _: detector),)
        )

    token = bus.register_event_handler(TEAM_BUILD_RELIABILITY, supply, {})
    monitor = build_reliability_components(
        ReliabilityConfig(enabled=True), member_name="lead", messager=None, team_name="research-team",
        sender_id="leader", is_leader=True,
    ).monitor
    signal = Signal(SignalKind.BEFORE_MODEL_CALL, "lead")
    await monitor.feed(signal)
    assert detector.observed == [signal]
    bus.unregister_event_handler(token)
    await monitor.feed(signal)
    assert detector.observed == [signal]
