# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Monitor L3 review routing for literal text-repetition hits (fix ②).

Literal L1/L2 text-repetition pendings route through the Reviewer second
opinion instead of hard-stopping: judge-confirmed abnormal commits the abort;
judge-normal flushes and releases the literal latch; judge unavailable /
invalid / failed falls back to the pre-② hard stop (never weaker than the
status quo). Plan-execution keeps its legacy fail-open (treat as normal).
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from openjiuwen.harness.agent_ras.monitor import AgentRASMonitor
from openjiuwen.harness.agent_ras.recovery.engine import RecoveryPolicy
from openjiuwen.harness.agent_ras.recovery.state import (
    PendingRecovery,
    SuppressFlushState,
)


class _StubAgents:
    """Record invoke_skill payloads; return a canned verdict or raise."""

    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error
        self.calls: list[dict] = []

    async def invoke_skill(self, *, role, skill_name, payload, timeout):
        self.calls.append({
            "role": role,
            "skill_name": skill_name,
            "payload": json.loads(payload),
            "timeout": timeout,
        })
        if self.error is not None:
            raise self.error
        return self.result


def _text_rep_pending() -> PendingRecovery:
    return PendingRecovery(
        source="text_repetition",
        recovery_profile="thinking_loop_text_rep",
        chunk_type="llm_output",
        mode="similar_clauses",
        count=5,
        start_pos=128,
        scanned_text="我需要再确认一下当前磁盘空间",
        thinking_excerpt="我需要再确认一下当前磁盘空间 ……",
        extra={"threshold": 5, "start_pos": 128},
    )


def _plan_exec_pending() -> PendingRecovery:
    return PendingRecovery(
        source="plan_execution_loop_lock",
        recovery_profile="thinking_loop_plan_exec",
        chunk_type="llm_reasoning",
        mode="plan_execution_loop_lock",
        extra={"channel": "plan_execution"},
    )


def _make_monitor(agents, pending: PendingRecovery):
    suppress = SuppressFlushState()
    suppress.record_pending(pending)
    notices: list[str] = []
    executor = SimpleNamespace(
        suppress_state=suppress,
        schedule_recovery_notice=notices.append,
        take_pending_recovery_notice=lambda: None,
    )
    detector = MagicMock(name="llm_thinking_loop")
    monitor = AgentRASMonitor(
        detectors=[detector],
        reporter=None,
        policy=RecoveryPolicy(),
        agents=agents,
        executor=executor,
    )
    ctx = SimpleNamespace(agent=None, session=None, extra={})
    return monitor, suppress, detector, ctx, notices


async def _run_review(monitor: AgentRASMonitor) -> None:
    task = monitor._review_task
    assert task is not None
    await asyncio.wait_for(task, timeout=5.0)
    assert monitor._review_task is None


class TestTextRepetitionL3Review:
    @pytest.mark.asyncio
    async def test_judge_abnormal_commits_abort_with_repetition_payload(self):
        agents = _StubAgents(result={
            "abnormal": True,
            "primary_fault": "semantic_deadlock",
            "confidence": 0.9,
            "rationale": "同一子句逐字反复且无推进",
        })
        monitor, suppress, detector, ctx, notices = _make_monitor(
            agents, _text_rep_pending(),
        )
        await monitor._dispatch_automatic_recovery(ctx)
        # Dispatch routes to the Reviewer instead of stopping immediately.
        assert suppress.review_awaiting is True
        await _run_review(monitor)

        assert suppress.resolved == "abnormal"
        assert monitor.abnormal_committed is True
        assert monitor.should_abort_stream is True
        assert len(notices) == 1
        assert len(agents.calls) == 1
        call = agents.calls[0]
        assert call["role"] == "recovery"
        assert call["skill_name"] == "llm-loop-review"
        first_verdict = call["payload"]["first_verdict"]
        assert first_verdict["repetition_mode"] == "similar_clauses"
        assert first_verdict["repetition_count"] == 5
        assert first_verdict["repetition_threshold"] == 5
        detector.release_text_repetition_latch.assert_not_called()

    @pytest.mark.asyncio
    async def test_judge_normal_flushes_and_releases_literal_latch(self):
        agents = _StubAgents(result={
            "abnormal": False,
            "primary_fault": "none",
            "confidence": 0.8,
            "rationale": "逐项核对清单，每轮对象不同",
        })
        monitor, suppress, detector, ctx, notices = _make_monitor(
            agents, _text_rep_pending(),
        )
        suppress.record_suppressed("llm_output", "被抑制的字面复读内容")
        await monitor._dispatch_automatic_recovery(ctx)
        await _run_review(monitor)

        assert suppress.resolved == "normal"
        assert monitor.abnormal_committed is False
        detector.release_text_repetition_latch.assert_called_once()
        detector.release_plan_execution_latch.assert_not_called()
        assert notices == []
        assert suppress.suppressed == {}

    @pytest.mark.asyncio
    async def test_judge_unavailable_falls_back_to_hard_stop(self):
        monitor, suppress, detector, ctx, notices = _make_monitor(
            None, _text_rep_pending(),
        )
        await monitor._dispatch_automatic_recovery(ctx)
        await _run_review(monitor)

        assert suppress.resolved == "abnormal"
        assert monitor.abnormal_committed is True
        assert len(notices) == 1
        detector.release_text_repetition_latch.assert_not_called()

    @pytest.mark.asyncio
    async def test_judge_exception_falls_back_to_hard_stop(self):
        agents = _StubAgents(error=RuntimeError("skill backend down"))
        monitor, suppress, detector, ctx, notices = _make_monitor(
            agents, _text_rep_pending(),
        )
        await monitor._dispatch_automatic_recovery(ctx)
        await _run_review(monitor)

        assert suppress.resolved == "abnormal"
        assert monitor.abnormal_committed is True

    @pytest.mark.asyncio
    async def test_invalid_verdict_falls_back_to_hard_stop(self):
        # abnormal=True must agree with primary_fault; this payload does not,
        # so the verdict stays fail-open and the literal hit falls back.
        agents = _StubAgents(result={
            "abnormal": True,
            "primary_fault": "none",
        })
        monitor, suppress, detector, ctx, notices = _make_monitor(
            agents, _text_rep_pending(),
        )
        await monitor._dispatch_automatic_recovery(ctx)
        await _run_review(monitor)

        assert suppress.resolved == "abnormal"
        assert monitor.abnormal_committed is True

    @pytest.mark.asyncio
    async def test_finalize_with_unresolved_text_rep_falls_back_to_hard_stop(self):
        monitor, suppress, detector, ctx, notices = _make_monitor(
            None, _text_rep_pending(),
        )
        # No review task ever started; stream ends with pending undecided.
        await monitor.finalize_stream_recovery(ctx)

        assert suppress.resolved == "abnormal"
        assert monitor.abnormal_committed is True
        assert len(notices) == 1


class TestPlanExecutionL3ReviewRegression:
    """Plan-exec pendings keep their pre-② fail-open (treat as normal)."""

    @pytest.mark.asyncio
    async def test_plan_exec_judge_unavailable_keeps_fail_open_normal(self):
        monitor, suppress, detector, ctx, notices = _make_monitor(
            None, _plan_exec_pending(),
        )
        await monitor._dispatch_automatic_recovery(ctx)
        await _run_review(monitor)

        assert suppress.resolved == "normal"
        assert monitor.abnormal_committed is False
        detector.release_plan_execution_latch.assert_called_once()
        detector.release_text_repetition_latch.assert_not_called()
        assert notices == []

    @pytest.mark.asyncio
    async def test_plan_exec_judge_normal_releases_plan_latch(self):
        agents = _StubAgents(result={
            "abnormal": False,
            "primary_fault": "none",
            "confidence": 0.9,
            "rationale": "逐步推进，非死锁",
        })
        monitor, suppress, detector, ctx, notices = _make_monitor(
            agents, _plan_exec_pending(),
        )
        await monitor._dispatch_automatic_recovery(ctx)
        await _run_review(monitor)

        assert suppress.resolved == "normal"
        assert monitor.abnormal_committed is False
        detector.release_plan_execution_latch.assert_called_once()

    @pytest.mark.asyncio
    async def test_plan_exec_finalize_still_pending_stays_normal(self):
        monitor, suppress, detector, ctx, notices = _make_monitor(
            None, _plan_exec_pending(),
        )
        await monitor.finalize_stream_recovery(ctx)

        assert suppress.resolved == "normal"
        assert monitor.abnormal_committed is False

    @pytest.mark.asyncio
    async def test_plan_exec_review_payload_carries_progress_evidence(self):
        # bf337187 去同源：复核 payload 必须携带程序化证据（首判 has_progress
        # 自述 + 检测器字面重复度），复核据此对抗式校验。novelty 只衡量字面
        # 重复、不衡量推进——note 必须明示，防止复核员把高 novelty 当推进。
        agents = _StubAgents(result={
            "abnormal": True,
            "primary_fault": "semantic_deadlock",
            "confidence": 0.9,
        })
        pending = _plan_exec_pending()
        pending.extra.update({
            "skill_has_progress": False,
            "progress_novelty": 0.45,
            "progress_novelty_baseline_windows": 2,
            "primary_fault": "semantic_deadlock",
        })
        monitor, suppress, detector, ctx, notices = _make_monitor(
            agents, pending,
        )
        await monitor._dispatch_automatic_recovery(ctx)
        await _run_review(monitor)

        assert len(agents.calls) == 1
        progress = agents.calls[0]["payload"]["progress_evidence"]
        assert progress["first_verdict_has_progress"] is False
        assert progress["clause_novelty_ratio"] == 0.45
        assert "not progress" in progress["novelty_note"]

    @pytest.mark.asyncio
    async def test_plan_exec_review_payload_first_window_omits_novelty_ratio(self):
        # 代码检视意见 ②：每模型调用首个评估窗口无历史基线，novelty 恒为
        # 1.0、不携带信息——payload 不发 clause_novelty_ratio，只发无基线说明，
        # 防止复核员把平凡的 1.0 当成推进证据。
        agents = _StubAgents(result={
            "abnormal": True,
            "primary_fault": "semantic_deadlock",
            "confidence": 0.9,
        })
        pending = _plan_exec_pending()
        pending.extra.update({
            "skill_has_progress": False,
            "progress_novelty": 1.0,
            "progress_novelty_baseline_windows": 0,
            "primary_fault": "semantic_deadlock",
        })
        monitor, suppress, detector, ctx, notices = _make_monitor(
            agents, pending,
        )
        await monitor._dispatch_automatic_recovery(ctx)
        await _run_review(monitor)

        assert len(agents.calls) == 1
        progress = agents.calls[0]["payload"]["progress_evidence"]
        assert progress["first_verdict_has_progress"] is False
        assert "clause_novelty_ratio" not in progress
        assert "no historical clause baseline" in progress["novelty_note"]

    @pytest.mark.asyncio
    async def test_text_rep_review_payload_has_empty_progress_evidence(self):
        # 字面重复路径无程序化推进证据 → progress_evidence 为空对象。
        agents = _StubAgents(result={
            "abnormal": True,
            "primary_fault": "semantic_deadlock",
        })
        monitor, suppress, detector, ctx, notices = _make_monitor(
            agents, _text_rep_pending(),
        )
        await monitor._dispatch_automatic_recovery(ctx)
        await _run_review(monitor)

        assert len(agents.calls) == 1
        assert agents.calls[0]["payload"]["progress_evidence"] == {}


class TestLastAbnormalRecoveryEvidence:
    """④: the committed pending is exposed for the rail's truncation tags."""

    @pytest.mark.asyncio
    async def test_abnormal_commit_records_pending(self):
        agents = _StubAgents(result={
            "abnormal": True,
            "primary_fault": "semantic_deadlock",
        })
        monitor, suppress, detector, ctx, notices = _make_monitor(
            agents, _text_rep_pending(),
        )
        await monitor._dispatch_automatic_recovery(ctx)
        await _run_review(monitor)

        assert monitor.last_abnormal_recovery is not None
        assert monitor.last_abnormal_recovery.start_pos == 128
        assert monitor.last_abnormal_recovery.chunk_type == "llm_output"
        assert monitor.should_abort_stream is True

    @pytest.mark.asyncio
    async def test_prepare_for_next_model_call_clears_pending(self):
        agents = _StubAgents(result={
            "abnormal": True,
            "primary_fault": "semantic_deadlock",
        })
        monitor, suppress, detector, ctx, notices = _make_monitor(
            agents, _text_rep_pending(),
        )
        await monitor._dispatch_automatic_recovery(ctx)
        await _run_review(monitor)
        assert monitor.last_abnormal_recovery is not None

        monitor.prepare_for_next_model_call()
        assert monitor.last_abnormal_recovery is None

    @pytest.mark.asyncio
    async def test_normal_resolution_never_records_pending(self):
        agents = _StubAgents(result={"abnormal": False, "primary_fault": "none"})
        monitor, suppress, detector, ctx, notices = _make_monitor(
            agents, _text_rep_pending(),
        )
        await monitor._dispatch_automatic_recovery(ctx)
        await _run_review(monitor)

        assert monitor.abnormal_committed is False
        assert monitor.last_abnormal_recovery is None
