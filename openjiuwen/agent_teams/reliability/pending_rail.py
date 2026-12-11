# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Deferred reliability rail: the extension build gate for team members.

The member build chain (``TeamAgent.configure`` → ``AgentConfigurator`` →
the manifest rail factory) is synchronous end to end, while the
``team.build_reliability`` extension chain must be awaited. This rail is
the lazy gate: it is constructed with a build plan only, and completes it
on the first ``before_invoke`` — the AgentRail hook that runs at the very
start of an invoke, before any model / tool signal the real rail consumes.
After the build it forwards every hook to the wrapped
:class:`ReliabilityRail` and publishes the built components back to the
build context's reuse slot, so the next rail rebuild picks up the
already-built components (the cross-cycle detector-window reuse semantics
match the no-bus build path's).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from openjiuwen.agent_teams.extensions.models import (
    TeamReliabilityBuildInput,
    TeamReliabilityContext,
)
from openjiuwen.core.common.logging import team_logger
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
from openjiuwen.harness.rails.base import DeepAgentRail

if TYPE_CHECKING:
    from openjiuwen.agent_teams.reliability.factory import ReliabilityComponents
    from openjiuwen.agent_teams.reliability.rail import ReliabilityRail
    from openjiuwen.core.events.protocol import ExtensionEventBusProtocol


@dataclass(slots=True)
class PendingReliabilityPlan:
    """Everything the deferred build needs, captured at rail construction.

    ``publish`` writes the built components back into the member's build
    context extras so a later rebuild reuses them instead of re-planning.
    """

    build_input: TeamReliabilityBuildInput
    context: TeamReliabilityContext
    bus: "ExtensionEventBusProtocol"
    factory_kwargs: dict[str, Any]
    publish: Callable[["ReliabilityComponents"], None]


class PendingReliabilityRail(DeepAgentRail):
    """Build the reliability components on first invoke, then delegate.

    Hooks before the build completes are no-ops: ``before_invoke`` — the
    build trigger — runs ahead of every signal-producing callback
    (``before_model_call`` / tool hooks), so the wrapped rail never misses
    a signal. A failed build aborts the member's invoke loudly: the
    callback framework records an ordinary exception and continues the
    round, so the build converts every failure to an ``AbortError`` whose
    ``cause`` is re-raised at the trigger boundary — the round never runs
    with the reliability hooks silently disabled.
    """

    priority = 5

    def __init__(self, plan: PendingReliabilityPlan) -> None:
        super().__init__()
        self._plan = plan
        self._rail: "ReliabilityRail | None" = None
        self._lock: Any | None = None
        # Bindings made while the rail is still pending (the leader binds
        # once at setup, before the first invoke runs the build): cached
        # here and applied to the wrapped rail when the build completes.
        self._local_sink: Callable[[Any], Awaitable[None]] | None = None
        self._route_notice_source: Callable[[], list[str]] | None = None

    @property
    def rail(self) -> "ReliabilityRail | None":
        """Return the wrapped rail once the deferred build completed."""
        return self._rail

    async def before_invoke(self, ctx: AgentCallbackContext) -> None:
        """Complete the deferred extension build, then run the wrapped hook."""
        await self._ensure_built(ctx)
        if self._rail is not None:
            await self._rail.before_invoke(ctx)

    async def _ensure_built(self, ctx: AgentCallbackContext) -> None:
        """Run the extension build once; concurrent entries wait on the lock."""
        if self._rail is not None:
            return
        if self._lock is None:
            self._lock = asyncio.Lock()
        # The build chain runs before the member's session is bound at
        # construction; the invoke context carries the live one.
        session_id = ctx.session.get_session_id() if ctx.session is not None else None
        async with self._lock:
            if self._rail is not None:
                return
            try:
                self._rail = await self._build(session_id)
            except Exception as exc:
                # The callback framework records an ordinary exception and
                # continues the round; a failed reliability build must abort
                # it instead — the member would otherwise run with no rail
                # while every later hook stays a silent no-op. AbortError
                # re-raises ``cause`` at the trigger boundary, so the
                # invoke fails with the original error.
                from openjiuwen.core.runner.callback.errors import AbortError

                raise AbortError(reason=f"reliability build failed: {exc}", cause=exc) from exc

    async def _build(self, session_id: str | None) -> "ReliabilityRail":
        """Trigger the build chain and assemble the real rail from its output."""
        from openjiuwen.agent_teams.extensions.events import build_team_reliability_factories
        from openjiuwen.agent_teams.reliability.factory import (
            build_reliability_components,
            reliability_rail_from_components,
        )

        output = await build_team_reliability_factories(
            self._plan.build_input,
            self._plan.context,
            bus=self._plan.bus,
            session_id=session_id,
        )
        detector_context = _detector_context(self._plan.build_input)
        detectors = [factory.create(detector_context) for factory in output.factories]
        components = build_reliability_components(
            _config_from(self._plan.context),
            member_name=self._plan.build_input.member_name or "",
            detectors=detectors,
            **self._plan.factory_kwargs,
        )
        self._plan.publish(components)
        rail = reliability_rail_from_components(components)
        # Re-apply the bindings cached before the build — the wrapped rail
        # did not exist when the leader bound its sink and route-notice
        # drain, so forwarding at bind time could only reach a later build.
        if self._local_sink is not None:
            rail.bind_local_sink(self._local_sink)
        if self._route_notice_source is not None:
            rail.bind_route_notice_source(self._route_notice_source)
        team_logger.info(
            "[reliability] extension build completed: member=%s factories=%d",
            self._plan.build_input.member_name,
            len(output.factories),
        )
        return rail

    # -- forwarded hooks (no-ops until the build completed) --

    async def on_user_message(self, ctx: AgentCallbackContext) -> None:
        if self._rail is not None:
            await self._rail.on_user_message(ctx)

    async def before_tool_call(self, ctx: AgentCallbackContext) -> None:
        if self._rail is not None:
            await self._rail.before_tool_call(ctx)

    async def after_tool_call(self, ctx: AgentCallbackContext) -> None:
        if self._rail is not None:
            await self._rail.after_tool_call(ctx)

    async def on_tool_exception(self, ctx: AgentCallbackContext) -> None:
        if self._rail is not None:
            await self._rail.on_tool_exception(ctx)

    async def on_model_exception(self, ctx: AgentCallbackContext) -> None:
        if self._rail is not None:
            await self._rail.on_model_exception(ctx)

    async def before_model_call(self, ctx: AgentCallbackContext) -> None:
        if self._rail is not None:
            await self._rail.before_model_call(ctx)

    async def after_model_call(self, ctx: AgentCallbackContext) -> None:
        if self._rail is not None:
            await self._rail.after_model_call(ctx)

    def bind_local_sink(self, sink: Callable[[Any], Awaitable[None]]) -> None:
        """Cache the leader's in-process anomaly sink; applied after the build.

        Called once at setup, before the first invoke runs the deferred
        build — forwarding alone would silently drop the binding, so it is
        cached and re-applied to the wrapped rail in ``_build``.
        """
        self._local_sink = sink
        if self._rail is not None:
            self._rail.bind_local_sink(sink)

    def bind_route_notice_source(self, source: Callable[[], list[str]]) -> None:
        """Cache the leader's pending route-notice drain; applied after the build."""
        self._route_notice_source = source
        if self._rail is not None:
            self._rail.bind_route_notice_source(source)


def _detector_context(build_input: TeamReliabilityBuildInput) -> Any:
    """Assemble the per-member detector context for instantiation."""
    from openjiuwen.agent_teams.extensions.models import TeamDetectorContext
    from openjiuwen.agent_teams.reliability.signals import SignalKind

    # Native in-process members produce the rail's lifecycle signals plus
    # the coordination-sourced message signal (the handler.py message feed).
    return TeamDetectorContext(
        member_name=build_input.member_name or "",
        signal_kinds=frozenset(SignalKind),
    )


def _config_from(context: TeamReliabilityContext) -> Any:
    """Rebuild a ReliabilityConfig view from the effective snapshot.

    Carries the remediation policy verbatim — a team with a configured
    ``severity_actions`` mapping keeps it on the bus path, matching the
    no-bus build that passes the full ``ReliabilityConfig``.
    """
    from openjiuwen.agent_teams.reliability.config import (
        ReliabilityConfig,
        RemediationPolicyConfig,
    )

    policy = context.policy if context.policy is not None else RemediationPolicyConfig()
    return ReliabilityConfig(
        enabled=True,
        detectors=context.detectors,
        policy=policy,
        restart_intensity=context.restart_intensity,
    )
