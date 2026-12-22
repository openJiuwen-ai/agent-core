# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AgentRASRail soft-stop: generic Termination control-flow."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import Termination
from openjiuwen.core.foundation.llm import AssistantMessage
from openjiuwen.harness.agent_ras.config import AgentRASConfig, RecoveryConfig
from openjiuwen.harness.rails.agent_ras_rail import AgentRASRail


def _termination() -> Termination:
    return Termination(
        StatusCode.CALLBACK_EXECUTION_ABORTED,
        msg="Agent RAS stream abort: thinking-loop",
        details={"soft_stop_needs_continue": True},
    )


def _make_rail() -> AgentRASRail:
    return AgentRASRail(monitor=MagicMock())


class TestInspectStreamChunk:
    @pytest.mark.asyncio
    async def test_raises_termination_when_abort_armed(self) -> None:
        rail = _make_rail()
        monitor = MagicMock()
        monitor.should_abort_stream = True
        monitor.last_abnormal_recovery = None
        rail._monitor_for = MagicMock(return_value=monitor)

        with pytest.raises(Termination) as ei:
            await rail.inspect_stream_chunk(MagicMock(), MagicMock())
        assert ei.value.details == {
            "soft_stop_needs_continue": True,
            "start_pos": 0,
            "abs_start": None,
            "chunk_type": "",
            "scanned_text": "",
            "literal_repeat": False,
        }
        assert "thinking-loop" in (ei.value.message or "")
        monitor.on_stream_chunk.assert_not_called()

    @pytest.mark.asyncio
    async def test_abort_details_carry_truncation_evidence(self) -> None:
        # ④: the committed pending's start_pos/abs_start/chunk_type/scanned_text
        # ride on the abort so react_agent can drop the repeated tail before
        # it is persisted to the model context. abs_start is the detector's
        # absolute offset in this call's stream text; it takes precedence
        # over window alignment.
        rail = _make_rail()
        monitor = MagicMock()
        monitor.should_abort_stream = True
        monitor.last_abnormal_recovery = SimpleNamespace(
            source="text_repetition",
            start_pos=256,
            chunk_type="llm_reasoning",
            scanned_text="repeated tail window",
            extra={"abs_start": 1024},
        )
        rail._monitor_for = MagicMock(return_value=monitor)

        with pytest.raises(Termination) as ei:
            await rail.inspect_stream_chunk(MagicMock(), MagicMock())
        assert ei.value.details == {
            "soft_stop_needs_continue": True,
            "start_pos": 256,
            "abs_start": 1024,
            "chunk_type": "llm_reasoning",
            "scanned_text": "repeated tail window",
            "literal_repeat": True,
        }

    @pytest.mark.asyncio
    async def test_abort_details_tolerate_invalid_start_pos(self) -> None:
        rail = _make_rail()
        monitor = MagicMock()
        monitor.should_abort_stream = True
        monitor.last_abnormal_recovery = SimpleNamespace(
            start_pos="not-a-number",
            chunk_type="llm_output",
        )
        rail._monitor_for = MagicMock(return_value=monitor)

        with pytest.raises(Termination) as ei:
            await rail.inspect_stream_chunk(MagicMock(), MagicMock())
        assert ei.value.details["start_pos"] == 0
        assert ei.value.details["chunk_type"] == "llm_output"


    @pytest.mark.asyncio
    async def test_abort_details_tolerate_invalid_abs_start(self) -> None:
        rail = _make_rail()
        monitor = MagicMock()
        monitor.should_abort_stream = True
        monitor.last_abnormal_recovery = SimpleNamespace(
            start_pos=13,
            chunk_type="llm_output",
            scanned_text="repeated tail window",
            extra={"abs_start": "not-a-number"},
        )
        rail._monitor_for = MagicMock(return_value=monitor)

        with pytest.raises(Termination) as ei:
            await rail.inspect_stream_chunk(MagicMock(), MagicMock())
        assert ei.value.details["abs_start"] is None
        assert ei.value.details["start_pos"] == 13


class TestBeforeInvokeRecoveryBudget:
    """⑥: before_invoke bridges RecoveryConfig.max_recovery_attempts."""

    async def _run(self, config=None) -> SimpleNamespace:
        rail = AgentRASRail(monitor=MagicMock(), config=config)
        ctx = SimpleNamespace(extra={})
        with patch.object(rail, "_ensure_steering_queue"), patch.object(
            rail, "_monitor_for"
        ) as monitor_for, patch.object(
            rail, "_warmup_agent_team", new=AsyncMock()
        ):
            monitor = MagicMock()
            monitor.start = AsyncMock()
            monitor.set_language = MagicMock()
            monitor_for.return_value = monitor
            await rail.before_invoke(ctx)
        return ctx

    @pytest.mark.asyncio
    async def test_default_budget_is_one(self) -> None:
        ctx = await self._run()
        assert ctx.extra["agent_ras_max_recovery_attempts"] == 1

    @pytest.mark.asyncio
    async def test_configured_budget_bridged(self) -> None:
        config = AgentRASConfig(recovery=RecoveryConfig(max_recovery_attempts=2))
        ctx = await self._run(config=config)
        assert ctx.extra["agent_ras_max_recovery_attempts"] == 2

    @pytest.mark.asyncio
    async def test_zero_budget_bridged(self) -> None:
        # 0 is a legal budget (exhaust on the first hit) and must bridge —
        # paired with the negative case below: 0 bridges, -1 does not.
        config = AgentRASConfig(recovery=RecoveryConfig(max_recovery_attempts=0))
        ctx = await self._run(config=config)
        assert ctx.extra["agent_ras_max_recovery_attempts"] == 0

    @pytest.mark.asyncio
    async def test_negative_budget_not_bridged(self) -> None:
        # Invalid config must not poison ctx.extra; react_agent falls back
        # to the compiled-in default.
        config = AgentRASConfig(recovery=RecoveryConfig(max_recovery_attempts=-1))
        ctx = await self._run(config=config)
        assert "agent_ras_max_recovery_attempts" not in ctx.extra

    @pytest.mark.asyncio
    async def test_forwards_chunks_when_not_aborting(self) -> None:
        rail = _make_rail()
        monitor = MagicMock()
        monitor.should_abort_stream = False
        monitor.abnormal_committed = False
        monitor.on_stream_chunk = AsyncMock()
        rail._monitor_for = MagicMock(return_value=monitor)

        chunk = MagicMock(reasoning_content="thinking", content="answer")
        await rail.inspect_stream_chunk(MagicMock(), chunk)
        assert monitor.on_stream_chunk.await_count == 2


class TestOnModelException:
    @pytest.mark.asyncio
    async def test_skips_termination(self) -> None:
        rail = _make_rail()
        monitor = MagicMock()
        rail._monitor_for = MagicMock(return_value=monitor)

        ctx = MagicMock(exception=_termination())
        await rail.on_model_exception(ctx)
        monitor.handle.assert_not_called()

    @pytest.mark.asyncio
    async def test_forwards_real_exception(self) -> None:
        rail = _make_rail()
        monitor = MagicMock()
        monitor.handle = AsyncMock()
        rail._monitor_for = MagicMock(return_value=monitor)

        ctx = MagicMock(exception=RuntimeError("boom"))
        await rail.on_model_exception(ctx)
        monitor.handle.assert_awaited_once()


class TestAfterModelCallTrimsRepeatedTail:
    """④ companion: finalize arms the abort for a text-repetition pending
    unresolved at stream end, but no later chunk exists to raise the armed
    Termination and the next round's prepare clears the state. The rail
    trims the repeated tail from the persisted assistant partial in place."""

    def _monitor(self, armed: bool, pending) -> MagicMock:
        monitor = MagicMock()
        monitor.should_abort_stream = armed
        monitor.last_abnormal_recovery = pending
        monitor.handle = AsyncMock()
        monitor.finalize_stream_recovery = AsyncMock()
        return monitor

    def _rail_with(self, monitor: MagicMock) -> AgentRASRail:
        rail = _make_rail()
        rail._monitor_for = MagicMock(return_value=monitor)
        return rail

    @pytest.mark.asyncio
    async def test_trims_repeated_tail_after_stream_end(self) -> None:
        monitor = self._monitor(True, SimpleNamespace(
            start_pos=13,
            chunk_type="llm_output",
            scanned_text="repeated tail window",
        ))
        rail = self._rail_with(monitor)
        response = AssistantMessage(
            content="productive head repeated tail window",
            reasoning_content="y" * 40,
        )
        await rail.after_model_call(
            SimpleNamespace(inputs=SimpleNamespace(response=response)),
        )
        assert response.content == "productive head repeated tail"
        assert response.reasoning_content == "y" * 40
        monitor.handle.assert_awaited_once()
        monitor.finalize_stream_recovery.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_abs_start_takes_precedence_over_window_alignment(self) -> None:
        # Detector-reported absolute offset wins even when the scanned window
        # no longer aligns with the partial (e.g. trimmed buffer), which is
        # exactly the case the alignment fallback cannot trim.
        monitor = self._monitor(True, SimpleNamespace(
            start_pos=0,
            chunk_type="llm_output",
            scanned_text="window that is not a suffix of the partial",
            extra={"abs_start": len("productive head")},
        ))
        rail = self._rail_with(monitor)
        response = AssistantMessage(content="productive head repeated tail window")
        await rail.after_model_call(
            SimpleNamespace(inputs=SimpleNamespace(response=response)),
        )
        assert response.content == "productive head"

    @pytest.mark.asyncio
    async def test_unarmed_monitor_leaves_partial_untouched(self) -> None:
        rail = self._rail_with(self._monitor(False, None))
        response = AssistantMessage(content="productive head repeated tail window")
        await rail.after_model_call(
            SimpleNamespace(inputs=SimpleNamespace(response=response)),
        )
        assert response.content == "productive head repeated tail window"

    @pytest.mark.asyncio
    async def test_non_assistant_response_left_untouched(self) -> None:
        rail = self._rail_with(self._monitor(True, SimpleNamespace(
            start_pos=13,
            chunk_type="llm_output",
            scanned_text="repeated tail window",
        )))
        response = SimpleNamespace(content="productive head repeated tail window")
        await rail.after_model_call(
            SimpleNamespace(inputs=SimpleNamespace(response=response)),
        )
        assert response.content == "productive head repeated tail window"
