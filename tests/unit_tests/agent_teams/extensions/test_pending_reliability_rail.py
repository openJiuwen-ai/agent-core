# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""End-to-end coverage for the deferred reliability build (lazy gate)."""
from __future__ import annotations

from typing import Any

import pytest
from openjiuwen.core.events import Event, ExtensionEventBus
from openjiuwen.core.events.types import OPS_BUILD_EVENT_TYPE, HandlerLevel

from openjiuwen.agent_teams.extensions.events import (
    TEAM_BUILD_RELIABILITY,
    build_team_reliability_factories,
    register_team_event_types,
)
from openjiuwen.agent_teams.extensions.models import (
    TeamReliabilityBuildOutput,
    TeamReliabilityBuildInput,
    TeamReliabilityContext,
    TeamReliabilityFactoryContribution,
)
from openjiuwen.agent_teams.reliability.pending_rail import (
    PendingReliabilityPlan,
    PendingReliabilityRail,
)
from openjiuwen.agent_teams.reliability.signals import Signal, SignalKind
from openjiuwen.agent_teams.schema.team import TeamRole
from openjiuwen.extensions.ops_build_handlers import team as team_ops

from openjiuwen.agent_teams.reliability.config import DetectorsConfig, RestartIntensityConfig

from types import SimpleNamespace


class _StubDetector:
    """A minimal detector satisfying the Detector protocol."""

    def __init__(self, name: str) -> None:
        self._name = name

    @property
    def name(self) -> str:
        return self._name

    def observe(self, signal: Signal) -> None:
        return None


class _NullResolver:
    async def resolve(self, session_id: str | None, team_name: str):
        del session_id, team_name
        return None

    async def list_teams(self):
        return []


async def _ready_bus() -> ExtensionEventBus:
    bus = ExtensionEventBus()
    register_team_event_types(bus)
    team_ops.register(bus, _NullResolver())
    await bus.trigger(Event(OPS_BUILD_EVENT_TYPE, None))
    return bus


def _plan(bus: ExtensionEventBus, extras: dict[str, Any]) -> PendingReliabilityPlan:
    """Build a plan whose publish writes into the given extras dict."""
    from openjiuwen.agent_teams.rails.team_context import TeamHandleKey

    return PendingReliabilityPlan(
        build_input=TeamReliabilityBuildInput(
            team_name="research-team",
            role=TeamRole.TEAMMATE,
            member_name="researcher",
        ),
        context=TeamReliabilityContext(
            enabled=True,
            detectors=DetectorsConfig(),
            restart_intensity=RestartIntensityConfig(),
        ),
        bus=bus,
        factory_kwargs={
            "messager": None,
            "team_name": "research-team",
            "sender_id": "researcher",
            "is_leader": False,
        },
        publish=lambda components: extras.__setitem__(
            TeamHandleKey.RELIABILITY_COMPONENTS, components
        ),
    )


class _LooseCtx:
    """A permissive callback-context stand-in for forwarded-hook smoke calls.

    Attribute reads default to None (``inputs`` etc.); ``push_steering``
    records instead of steering — enough to exercise the wrapped rail's
    hooks without a real harness. ``session`` is settable for the
    session-extraction test.
    """

    def __init__(self, session: Any = None) -> None:
        self.steered: list[str] = []
        self._session = session

    @property
    def session(self) -> Any:
        return self._session

    def __getattr__(self, name: str) -> Any:
        return None

    def push_steering(self, message: str) -> None:
        self.steered.append(message)


class _StubSession:
    """Minimal session stand-in exposing get_session_id."""

    def __init__(self, session_id: str) -> None:
        self._session_id = session_id

    def get_session_id(self) -> str:
        return self._session_id


@pytest.mark.asyncio
async def test_pending_rail_uses_the_invoke_context_session() -> None:
    """The extension chain runs under the live session from the invoke context."""
    seen_sessions: list[str | None] = []

    async def record_session(event, ops, next_handler):
        context = ops.session_context if ops is not None else None
        seen_sessions.append(context.session_id if context is not None else None)
        return await next_handler(event)

    bus = await _ready_bus()
    bus.register_event_handler(
        TEAM_BUILD_RELIABILITY, record_session, {}, handler_level=HandlerLevel.USER
    )
    extras: dict[str, Any] = {}
    rail = PendingReliabilityRail(_plan(bus, extras))
    ctx = _LooseCtx(session=_StubSession("live-session-1"))
    await rail.before_invoke(ctx)  # type: ignore[arg-type]
    assert seen_sessions == ["live-session-1"]
    # Without a session on the context the chain runs with no session —
    # the CORE reads bindings, not the session.
    seen_sessions.clear()
    extras.clear()
    rail2 = PendingReliabilityRail(_plan(bus, extras))
    await rail2.before_invoke(_LooseCtx())  # type: ignore[arg-type]
    assert seen_sessions == [None]


@pytest.mark.asyncio
async def test_pending_rail_builds_on_first_invoke_and_publishes() -> None:
    """The deferred build runs on before_invoke; hooks before it are no-ops."""
    bus = await _ready_bus()

    async def append_plugin(event, ops, next_handler):
        output = await next_handler(event)
        extra = TeamReliabilityFactoryContribution(
            name="my-plugin.drift",
            create=lambda ctx: _StubDetector("my-plugin.drift"),
        )
        return TeamReliabilityBuildOutput(factories=(*output.factories, extra))

    bus.register_event_handler(TEAM_BUILD_RELIABILITY, append_plugin, {}, handler_level=HandlerLevel.USER)

    extras: dict[str, Any] = {}
    rail = PendingReliabilityRail(_plan(bus, extras))
    assert rail.rail is None

    # Hooks before the build are silent no-ops (the gate has not opened).
    ctx = _LooseCtx()
    await rail.before_tool_call(ctx)  # type: ignore[arg-type]
    assert rail.rail is None

    # before_invoke opens the gate: the extension chain runs, the real rail is
    # assembled, and the components are published back into the reuse slot.
    await rail.before_invoke(ctx)  # type: ignore[arg-type]
    assert rail.rail is not None
    from openjiuwen.agent_teams.rails.team_context import TeamHandleKey

    components = extras[TeamHandleKey.RELIABILITY_COMPONENTS]
    assert components is not None
    detector_names = [d.name for d in components.monitor._detectors]
    assert "my-plugin.drift" in detector_names
    # The default configured detectors are present too (append, not replace).
    from openjiuwen.agent_teams.reliability.factory import build_member_detectors

    default_names = [d.name for d in build_member_detectors(DetectorsConfig())]
    assert detector_names[: len(default_names)] == default_names

    # After the build, hooks forward to the wrapped rail (no crash).
    await rail.before_model_call(ctx)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_pending_rail_handler_fault_is_isolated_by_the_framework() -> None:
    """A raising handler is isolated by the framework; the chain falls to CORE.

    Same fault tolerance as the phase-one events: a failing USER handler is
    skipped (logged by the bus), the CORE default set is assembled, and the
    member still gets its reliability components. No silent no-rail state.
    """
    bus = await _ready_bus()

    async def broken_plugin(event, ops, next_handler):
        del event, ops, next_handler
        raise RuntimeError("plugin exploded")

    bus.register_event_handler(TEAM_BUILD_RELIABILITY, broken_plugin, {}, handler_level=HandlerLevel.USER)

    extras: dict[str, Any] = {}
    rail = PendingReliabilityRail(_plan(bus, extras))
    await rail.before_invoke(_LooseCtx())  # type: ignore[arg-type]
    # The CORE defaults still built the rail — isolation, not failure.
    assert rail.rail is not None
    from openjiuwen.agent_teams.rails.team_context import TeamHandleKey

    components = extras[TeamHandleKey.RELIABILITY_COMPONENTS]
    assert components is not None
    from openjiuwen.agent_teams.reliability.factory import build_member_detectors

    default_names = [d.name for d in build_member_detectors(DetectorsConfig())]
    assert [d.name for d in components.monitor._detectors] == default_names


@pytest.mark.asyncio
async def test_build_entry_with_none_context_detectors_yields_empty_defaults() -> None:
    """A context without a detectors config yields an empty default set."""
    bus = await _ready_bus()
    output = await build_team_reliability_factories(
        TeamReliabilityBuildInput(team_name="t", role=TeamRole.TEAMMATE, member_name="m"),
        TeamReliabilityContext(enabled=True),
        bus=bus,
        session_id="s",
    )
    assert output.factories == ()


def _leader_plan(bus: ExtensionEventBus, extras: dict[str, Any]) -> PendingReliabilityPlan:
    """A leader plan: the wrapped rail carries a local anomaly reporter."""
    from openjiuwen.agent_teams.rails.team_context import TeamHandleKey

    return PendingReliabilityPlan(
        build_input=TeamReliabilityBuildInput(
            team_name="research-team",
            role=TeamRole.LEADER,
            member_name="leader",
        ),
        context=TeamReliabilityContext(
            enabled=True,
            monitor_roles=("leader",),
            detectors=DetectorsConfig(),
            restart_intensity=RestartIntensityConfig(),
        ),
        bus=bus,
        factory_kwargs={
            "messager": None,
            "team_name": "research-team",
            "sender_id": "leader",
            "is_leader": True,
        },
        publish=lambda components: extras.__setitem__(
            TeamHandleKey.RELIABILITY_COMPONENTS, components
        ),
    )


@pytest.mark.asyncio
async def test_bindings_cached_while_pending_reach_the_wrapped_rail() -> None:
    """Sink / route-notice bindings made before the build are applied, not dropped.

    The leader binds once at setup, before the first invoke runs the
    deferred build — the cache is what carries the binding across the gap.
    """
    bus = await _ready_bus()
    extras: dict[str, Any] = {}
    rail = PendingReliabilityRail(_leader_plan(bus, extras))

    async def sink(anomaly: Any) -> None:
        del anomaly

    rail.bind_local_sink(sink)
    rail.bind_route_notice_source(lambda: ["route-notice-1"])
    assert rail.rail is None

    await rail.before_invoke(_LooseCtx())  # type: ignore[arg-type]
    reporter = rail.rail._local_reporter
    assert reporter is not None
    assert reporter._sink is sink
    assert reporter.take_route_notices() == ["route-notice-1"]


def test_config_from_carries_the_policy_snapshot() -> None:
    """The bus path keeps the configured remediation policy, not the defaults."""
    from openjiuwen.agent_teams.reliability.config import RemediationPolicyConfig
    from openjiuwen.agent_teams.reliability.pending_rail import _config_from

    policy = RemediationPolicyConfig()
    config = _config_from(
        TeamReliabilityContext(
            enabled=True,
            detectors=DetectorsConfig(),
            restart_intensity=RestartIntensityConfig(),
            policy=policy,
        )
    )
    # The snapshot deep-copies its sections, so the carried policy is an
    # equal copy rather than the same object — what matters is it is not
    # the default policy.
    assert config.policy == policy
    assert config.policy is not policy

    default = _config_from(
        TeamReliabilityContext(
            enabled=True,
            detectors=DetectorsConfig(),
            restart_intensity=RestartIntensityConfig(),
        )
    )
    assert default.policy == RemediationPolicyConfig()


@pytest.mark.asyncio
async def test_failed_build_aborts_the_round_under_real_dispatch() -> None:
    """A broken factory aborts the invoke under the real callback framework.

    The framework records an ordinary exception and continues the round
    (``framework.trigger``'s plain ``except Exception`` logs and moves on),
    so without the ``AbortError`` conversion the member would run the whole
    round with no reliability rail while every later hook stays a no-op.
    The conversion re-raises the original error at the trigger boundary.
    """
    from openjiuwen.core.single_agent.agent_callback_manager import AgentCallbackManager
    from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, AgentCallbackEvent

    bus = await _ready_bus()

    def explode(_ctx: Any) -> Any:
        raise RuntimeError("detector exploded")

    async def broken_factory_plugin(event, ops, next_handler):
        output = await next_handler(event)
        extra = TeamReliabilityFactoryContribution(name="my-plugin.boom", create=explode)
        return TeamReliabilityBuildOutput(factories=(*output.factories, extra))

    bus.register_event_handler(
        TEAM_BUILD_RELIABILITY, broken_factory_plugin, {}, handler_level=HandlerLevel.USER
    )
    extras: dict[str, Any] = {}
    rail = PendingReliabilityRail(_plan(bus, extras))

    manager = AgentCallbackManager("reliability-abort-test")
    await manager.register_rail(rail, None)
    try:
        with pytest.raises(RuntimeError, match="detector exploded"):
            await manager.execute(AgentCallbackEvent.BEFORE_INVOKE, AgentCallbackContext(agent=None))
    finally:
        await manager.clear()
    assert rail.rail is None
