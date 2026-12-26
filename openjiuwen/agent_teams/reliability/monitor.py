# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Per-member detector aggregator."""

from __future__ import annotations

import asyncio

from openjiuwen.agent_teams.reliability.anomaly import Anomaly
from openjiuwen.agent_teams.reliability.detectors.base import Detector
from openjiuwen.agent_teams.reliability.remediation.action import RemediationAction
from openjiuwen.agent_teams.reliability.remediation.policy import RemediationPolicy
from openjiuwen.agent_teams.reliability.reporter import AnomalyReporter
from openjiuwen.agent_teams.reliability.signals import Signal
from openjiuwen.core.common.logging import team_logger


class ReliabilityMonitor:
    """Aggregate one member's detectors and route their anomalies by policy.

    Lives in the member's process (attached via ``ReliabilityRail``), so
    detection runs where the signals originate. Each ``feed`` fans the signal
    out to every detector and routes each anomaly: report to the leader (for
    REPORT_LEADER / ESCALATE_USER) or log (for OBSERVE_ONLY). The produced
    anomalies are returned so the rail can apply reversible local steering. A
    misbehaving detector is logged and skipped so one bad detector never
    blocks the others.
    """

    def __init__(self, detectors: list[Detector], reporter: AnomalyReporter, policy: RemediationPolicy) -> None:
        self._detectors = detectors
        self._reporter = reporter
        self._policy = policy
        self._native_detectors = detectors
        self._build_target = None
        self._build_binding = None
        self._build_lock = asyncio.Lock()

    def configure_extensions(self, config, team_name: str, member_name: str, is_leader: bool) -> None:
        """Keep detector windows on the monitor across fresh wrappers of the same member."""
        self._build_target = (config, team_name, member_name, is_leader)

    async def _refresh_detectors(self) -> None:
        from openjiuwen.agent_teams.extensions.events import (
            TEAM_BUILD_RELIABILITY, build_team_reliability_factories,
        )
        from openjiuwen.agent_teams.extensions.models import (
            TeamDetectorContext, TeamReliabilityBuildInput, TeamReliabilityContext,
        )
        from openjiuwen.agent_teams.reliability.signals import SignalKind
        from openjiuwen.agent_teams.schema.team import TeamRole
        from openjiuwen.core.runner import Runner

        async with self._build_lock:
            bus = Runner.get_team_extension_bus()
            if bus is None or not bus.has_event_handlers(TEAM_BUILD_RELIABILITY):
                self._build_binding = None
                self._detectors = self._native_detectors
                return
            binding = (id(bus), bus.handler_revision(TEAM_BUILD_RELIABILITY))
            if self._build_binding == binding:
                return
            config, team_name, member, leader = self._build_target
            role = TeamRole.LEADER if leader else TeamRole.TEAMMATE
            context = TeamReliabilityContext(
                enabled=config.enabled, monitor_roles=tuple(config.monitor_roles),
                detectors=config.detectors.model_copy(deep=True), policy=config.policy.model_copy(deep=True),
                restart_intensity=config.restart_intensity.model_copy(deep=True),
            )
            output = await build_team_reliability_factories(
                TeamReliabilityBuildInput(team_name, role, member), context, bus=bus,
            )
            facts = TeamDetectorContext(member, frozenset(kind for kind in SignalKind if kind != SignalKind.MESSAGE))
            detectors = [item.create(facts) for item in output.factories]
            if not all(callable(getattr(item, "observe", None)) and callable(getattr(item, "reset", None))
                       and getattr(item, "name", None) for item in detectors):
                raise ValueError("Invalid team reliability detector")
            self._detectors = detectors
            self._build_binding = binding

    async def feed(self, signal: Signal) -> list[Anomaly]:
        """Run every detector against the signal; route and return anomalies."""
        if self._build_target is not None:
            try:
                await self._refresh_detectors()
            except Exception:
                team_logger.warning("Failed to build team detectors, retaining native monitoring", exc_info=True)
                self._detectors = self._native_detectors
        produced: list[Anomaly] = []
        for detector in self._detectors:
            try:
                anomaly = detector.observe(signal)
            except Exception:
                team_logger.error("reliability detector %s raised on observe", detector.name, exc_info=True)
                continue
            if anomaly is None:
                continue
            produced.append(anomaly)
            await self._route(anomaly)
        return produced

    async def _route(self, anomaly: Anomaly) -> None:
        """Report to the leader, or log when the policy says observe-only."""
        actions = self._policy.actions_for(anomaly.severity)
        if RemediationAction.REPORT_LEADER in actions or RemediationAction.ESCALATE_USER in actions:
            await self._reporter.report(anomaly)
        elif RemediationAction.OBSERVE_ONLY in actions:
            team_logger.info(
                "reliability observe-only: member=%s kind=%s %s",
                anomaly.member_name,
                anomaly.kind.value,
                anomaly.summary,
            )

    def reset(self) -> None:
        """Reset all detectors for a new round."""
        for detector in self._detectors:
            detector.reset()
