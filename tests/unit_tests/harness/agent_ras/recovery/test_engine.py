# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Recovery policy behavior for detected Agent RAS anomalies."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
from openjiuwen.harness.agent_ras.config import RecoveryPolicyConfig, RepeatToolConfig
from openjiuwen.harness.agent_ras.detectors.repeat_tool import RepeatToolCallDetector
from openjiuwen.harness.agent_ras.models import (
    Anomaly,
    AnomalyKind,
    Severity,
    Signal,
    SignalKind,
)
from openjiuwen.harness.agent_ras.monitor import AgentRASMonitor
from openjiuwen.harness.agent_ras.recovery.engine import (
    LocalAutoRecovery,
    RecoveryExecutor,
    RecoveryPolicy,
)


class _RecordingSession:
    def __init__(self) -> None:
        self.stream_events: list[object] = []
        self._state: dict[str, object] = {}

    async def write_stream(self, event: object) -> None:
        self.stream_events.append(event)

    def get_state(self, key: str, default: object = None) -> object:
        return self._state.get(key, default)

    def update_state(self, values: dict[str, object]) -> None:
        self._state.update(values)


@pytest.mark.asyncio
@pytest.mark.parametrize("has_anomaly", [False, True])
async def test_detection_awaits_future_before_recording(has_anomaly: bool) -> None:
    """A detector may return an awaitable resolving to an anomaly or None."""
    anomaly = Anomaly(
        detector="repeat_tool_call",
        kind=AnomalyKind.TOOL_CALL_LOOP,
        severity=Severity.CRITICAL,
        member_name="agent",
        summary="repeated tool call",
    )
    loop = asyncio.get_running_loop()
    result: asyncio.Future[Anomaly | None] = loop.create_future()
    loop.call_soon(result.set_result, anomaly if has_anomaly else None)
    monitor = AgentRASMonitor(
        detectors=[SimpleNamespace(observe=lambda signal: result)],
        reporter=None,
        policy=RecoveryPolicy(),
    )
    signal = Signal(kind=SignalKind.AFTER_TOOL_CALL, member_name="agent")

    expected = [anomaly] if has_anomaly else []
    assert await monitor.detection(signal) == expected
    assert [event.anomaly for event in await monitor.get_recent_events(1)] == expected


@pytest.mark.asyncio
async def test_critical_tool_call_loop_force_finishes_current_round() -> None:
    """A confirmed no-progress loop must not continue after its breaker fires."""
    policy = RecoveryPolicy.from_config(RecoveryPolicyConfig())
    executor = RecoveryExecutor(LocalAutoRecovery(policy))
    session = _RecordingSession()
    ctx = AgentCallbackContext(agent=SimpleNamespace(ability_manager=None), session=session)
    ctx.bind_steering_queue(asyncio.Queue())
    anomaly = Anomaly(
        detector="repeat_tool_call",
        kind=AnomalyKind.TOOL_CALL_LOOP,
        severity=Severity.CRITICAL,
        member_name="product-strategist",
        summary="tool_call_loop on view_task",
        evidence={
            "detector_kind": "global_circuit_breaker",
            "tool_name": "view_task",
            "count": 10,
        },
    )

    await executor.apply(ctx, anomaly, policy.ops_for(anomaly))

    request = ctx.consume_force_finish()
    assert request is not None
    assert request.result["result_type"] == "error"
    assert request.result["code"] == "loop_guard_aborted"
    assert "view_task" in request.result["output"]
    error_events = [
        event for event in session.stream_events if getattr(event, "type", None) == "error"
    ]
    assert error_events
    assert error_events[0].payload["code"] == "loop_guard_aborted"


@pytest.mark.asyncio
async def test_identical_view_task_results_trip_breaker_at_threshold() -> None:
    """The production detector-to-recovery chain stops repeated task polling."""
    policy = RecoveryPolicy.from_config(RecoveryPolicyConfig())
    executor = RecoveryExecutor(LocalAutoRecovery(policy))
    detector = RepeatToolCallDetector(
        RepeatToolConfig(
            warning_threshold=2,
            critical_threshold=4,
            global_breaker_threshold=3,
            unknown_tool_threshold=100,
        )
    )
    monitor = AgentRASMonitor(
        detectors=[detector],
        reporter=None,
        policy=policy,
        executor=executor,
        member_name="product-strategist",
    )
    session = _RecordingSession()
    ctx = AgentCallbackContext(
        agent=SimpleNamespace(ability_manager=None),
        session=session,
    )
    ctx.bind_steering_queue(asyncio.Queue())
    signal = Signal(
        kind=SignalKind.AFTER_TOOL_CALL,
        member_name="product-strategist",
        tool_name="view_task",
        tool_args={"action": "list"},
        tool_result={"content": "no claimable tasks"},
    )

    await monitor.start(ctx)
    try:
        await monitor.handle(signal, ctx)
        await monitor.handle(signal, ctx)
        assert not ctx.has_force_finish_request

        anomalies = await monitor.handle(signal, ctx)

        assert any(
            anomaly.kind == AnomalyKind.TOOL_CALL_LOOP and anomaly.severity == Severity.CRITICAL
            for anomaly in anomalies
        )
        request = ctx.consume_force_finish()
        assert request is not None
        assert request.result["result_type"] == "error"
    finally:
        await monitor.stop()
