# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Round-crash failure reporting: harness give-up to leader mailbox."""

from __future__ import annotations

from typing import Any

import pytest

from openjiuwen.agent_teams.extensions.events import build_team_reliability_factories
from openjiuwen.agent_teams.extensions.models import (
    TeamReliabilityBuildInput,
    TeamReliabilityBuildOutput,
    TeamReliabilityFactoryContribution,
    TeamReliabilityContext,
)
from openjiuwen.core.events import Event, HandlerLevel
from openjiuwen.core.events.bus import ExtensionEventBus


def _contribution(name: str) -> TeamReliabilityFactoryContribution:
    def _create(context: Any) -> None:
        del context

    return TeamReliabilityFactoryContribution(name=name, create=_create)


def _build_input() -> TeamReliabilityBuildInput:
    return TeamReliabilityBuildInput(
        team_name="team-x",
        role="teammate",
        member_name="worker-1",
    )


def _context() -> TeamReliabilityContext:
    from openjiuwen.agent_teams.reliability.config import DetectorsConfig

    return TeamReliabilityContext(
        enabled=True,
        monitor_roles=("teammate",),
        detectors=DetectorsConfig(),
    )


async def _register_duplicate_handler(bus: ExtensionEventBus) -> None:
    async def duplicate_handler(
        event: Event,
        ops: Any | None,
        next_handler: Any,
    ) -> TeamReliabilityBuildOutput:
        del ops
        base = await next_handler(event)
        if not isinstance(base, TeamReliabilityBuildOutput):
            return base
        # Mirror the probe plugin: reuse the first factory's name verbatim.
        reused = base.factories[0].name
        return TeamReliabilityBuildOutput(
            factories=(*base.factories, _contribution(reused)),
        )

    bus.register_event_handler(
        "team.build_reliability",
        duplicate_handler,
        {},
        HandlerLevel.USER,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_name", [123, "", None, {"a": 1}])
async def test_invalid_contribution_name_rejected(bad_name: Any) -> None:
    """A non-string or empty contribution name is rejected at the build point."""
    from openjiuwen.agent_teams.extensions.events import register_team_event_types
    from openjiuwen.core.common.exception.errors import ValidationError
    from openjiuwen.core.events.types import OPS_BUILD_EVENT_TYPE

    bus = ExtensionEventBus()
    register_team_event_types(bus)
    await bus.trigger(Event(OPS_BUILD_EVENT_TYPE, None))

    async def bad_name_handler(
        event: Event,
        ops: Any | None,
        next_handler: Any,
    ) -> TeamReliabilityBuildOutput:
        del ops
        base = await next_handler(event)
        if not isinstance(base, TeamReliabilityBuildOutput):
            return base
        return TeamReliabilityBuildOutput(
            factories=(*base.factories, TeamReliabilityFactoryContribution(name=bad_name, create=_noop_create)),
        )

    bus.register_event_handler("team.build_reliability", bad_name_handler, {}, HandlerLevel.USER)
    with pytest.raises(ValidationError) as failure:
        await build_team_reliability_factories(
            _build_input(),
            _context(),
            bus=bus,
            session_id="sess-1",
        )
    assert "invalid name" in str(failure.value)


def _noop_create(context: Any) -> None:
    del context


@pytest.mark.asyncio
async def test_duplicate_names_error_lists_conflicts() -> None:
    """The duplicate-name rejection names the conflicting factory names."""
    from openjiuwen.agent_teams.extensions.events import register_team_event_types
    from openjiuwen.core.common.exception.errors import ValidationError
    from openjiuwen.core.events.types import OPS_BUILD_EVENT_TYPE

    bus = ExtensionEventBus()
    register_team_event_types(bus)
    await bus.trigger(Event(OPS_BUILD_EVENT_TYPE, None))
    await _register_duplicate_handler(bus)
    with pytest.raises(ValidationError) as failure:
        await build_team_reliability_factories(
            _build_input(),
            _context(),
            bus=bus,
            session_id="sess-1",
        )
    message = str(failure.value)
    assert "duplicate contribution names" in message
    assert "[" in message and "]" in message, "reason should list the duplicated names"


# ---------------------------------------------------------------------------
# Stream controller failure reporting
# ---------------------------------------------------------------------------


class _RecordingSink:
    def __init__(self, fail: bool = False) -> None:
        self.calls: list[tuple[int, str]] = []
        self._fail = fail

    async def __call__(self, round_id: int, error: str) -> None:
        self.calls.append((round_id, error))
        if self._fail:
            raise RuntimeError("mailbox unavailable")


def _make_controller(sink: Any | None):
    """Build a minimal StreamController over fakes (no harness required)."""
    from openjiuwen.agent_teams.agent.stream_controller import StreamController
    from openjiuwen.agent_teams.agent.state import TeamAgentState

    state = TeamAgentState()
    blueprint = type("Blueprint", (), {"member_name": "worker-1"})()
    resources = type("Resources", (), {"harness": None})()
    statuses: list[str] = []
    executions: list[str] = []

    async def record_status(status: Any) -> None:
        statuses.append(status.value)

    async def record_execution(execution: Any) -> None:
        executions.append(execution.value)

    controller = StreamController(
        blueprint_getter=lambda: blueprint,
        state=state,
        resources=resources,
        status_updater=record_status,
        execution_updater=record_execution,
        failure_report_sink=sink,
    )
    return controller, statuses, executions


@pytest.mark.asyncio
async def test_round_died_reaches_sink() -> None:
    """A round_died failure reaches the sink once for the failed round.

    The harness settles each round once and round ids increase
    monotonically, so one failed event maps to one report — no
    de-duplication state to exercise.
    """
    sink = _RecordingSink()
    controller, statuses, executions = _make_controller(sink)

    await controller._map_round(
        "failed",
        round_id=7,
        result={"failure_kind": "round_died", "error": "[132006] duplicate names: ['acme.x']"},
    )

    assert sink.calls == [(7, "[132006] duplicate names: ['acme.x']")]
    # The execution pipeline walked the FAILED -> IDLE edges.
    assert "FAILED" in [status.upper() for status in executions]
    assert "IDLE" in [status.upper() for status in executions]


@pytest.mark.asyncio
async def test_model_task_failed_not_reported() -> None:
    """Structured task failures (model errors) keep their own path: no report."""
    sink = _RecordingSink()
    controller, _, _ = _make_controller(sink)

    await controller._map_round(
        "failed",
        round_id=3,
        result={"result_type": "error", "error": "[181001] model call failed"},
    )
    assert sink.calls == []


@pytest.mark.asyncio
async def test_round_died_report_is_best_effort() -> None:
    """A sink exception is swallowed; the status mapping still completes."""
    sink = _RecordingSink(fail=True)
    controller, _, executions = _make_controller(sink)

    await controller._map_round(
        "failed",
        round_id=9,
        result={"failure_kind": "round_died", "error": "boom"},
    )
    assert len(sink.calls) == 1  # the attempt happened and was recorded
    # The status pipeline ran to completion despite the sink failure.
    assert "idle" in [status.lower() for status in executions]


@pytest.mark.asyncio
async def test_no_sink_is_silent() -> None:
    """A None sink (test wiring, leader-less assembly) is a no-op."""
    controller, _, _ = _make_controller(None)
    await controller._map_round(
        "failed",
        round_id=4,
        result={"failure_kind": "round_died", "error": "boom"},
    )


# ---------------------------------------------------------------------------
# Leader-side delivery (TeamAgent._report_round_death_to_leader)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_report_round_death_delivers_to_leader_mailbox() -> None:
    """The team agent writes a JSON protocol message addressed to the leader."""
    from openjiuwen.agent_teams.agent.team_agent import TeamAgent

    sent: list[dict[str, Any]] = []

    class _MessageManager:
        async def send_message(self, **kwargs: Any) -> None:
            sent.append(kwargs)

    class _Backend:
        team_name = "team-x"

        async def resolve_leader_member_name(self) -> str:
            return "team-leader"

    class _Infra:
        team_name = "team-x"
        message_manager = _MessageManager()
        team_backend = _Backend()

    blueprint = type("Blueprint", (), {"member_name": "worker-1", "role": "teammate"})()
    agent = TeamAgent.__new__(TeamAgent)
    agent._configurator = type(
        "Configurator", (), {"infra": _Infra(), "blueprint": blueprint, "role": "teammate"}
    )()

    await agent._report_round_death_to_leader(
        5,
        "[132006] duplicate contribution names: ['acme.x']",
    )

    assert len(sent) == 1
    message = sent[0]
    assert message["to_member_name"] == "team-leader"
    assert message["from_member_name"] == "worker-1"
    assert message["protocol"] == "json"
    content = message["content"]
    # Natural-language body for the leader LLM (escalation-message style),
    # rendered through i18n in the team language, carrying the member and
    # the raw failure text verbatim. The round id stays out of the body
    # (no leader-side reference frame) and is logged on delivery instead.
    assert "[失败上报]" in content
    assert "worker-1" in content
    assert "FAILED" in content
    assert "acme.x" in content
    assert "第" not in content and "轮" not in content


@pytest.mark.asyncio
async def test_report_round_death_renders_english() -> None:
    """The report follows the team language via i18n: English teams get English."""
    from openjiuwen.agent_teams import i18n
    from openjiuwen.agent_teams.agent.team_agent import TeamAgent

    sent: list[dict[str, Any]] = []

    class _MessageManager:
        async def send_message(self, **kwargs: Any) -> None:
            sent.append(kwargs)

    class _Backend:
        team_name = "team-x"

        async def resolve_leader_member_name(self) -> str:
            return "team-leader"

    class _Infra:
        team_name = "team-x"
        message_manager = _MessageManager()
        team_backend = _Backend()

    blueprint = type("Blueprint", (), {"member_name": "worker-1", "role": "teammate"})()
    agent = TeamAgent.__new__(TeamAgent)
    agent._configurator = type(
        "Configurator", (), {"infra": _Infra(), "blueprint": blueprint, "role": "teammate"}
    )()

    original = i18n.get_language()
    i18n.set_language("en")
    try:
        await agent._report_round_death_to_leader(6, "[132006] duplicate names: ['acme.x']")
    finally:
        i18n.set_language(original)

    content = sent[0]["content"]
    assert "[Failure report]" in content
    assert "acme.x" in content
    assert "status=cancelled" in content
    assert "round 6" not in content


@pytest.mark.asyncio
async def test_report_round_death_skips_leader_self() -> None:
    """A leader reporting its own death would loop; it stays silent."""
    from openjiuwen.agent_teams.agent.team_agent import TeamAgent

    sent: list[dict[str, Any]] = []

    class _MessageManager:
        async def send_message(self, **kwargs: Any) -> None:
            sent.append(kwargs)

    class _Infra:
        team_name = "team-x"
        message_manager = _MessageManager()
        team_backend = None

    blueprint = type("Blueprint", (), {"member_name": "team-leader", "role": "leader"})()
    agent = TeamAgent.__new__(TeamAgent)
    agent._configurator = type(
        "Configurator", (), {"infra": _Infra(), "blueprint": blueprint, "role": "leader"}
    )()

    await agent._report_round_death_to_leader(1, "boom")
    assert sent == []
