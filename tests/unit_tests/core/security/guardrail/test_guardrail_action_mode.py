# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for BaseGuardrail action mode, min_block_level, and on_risk hook."""

import pytest

from openjiuwen.core.common.exception.errors import GuardrailError
from openjiuwen.core.runner.callback.errors import AbortError
from openjiuwen.core.security.guardrail import (
    BaseGuardrail,
    GuardrailAction,
    GuardrailBackend,
    GuardrailContentType,
    GuardrailContext,
    GuardrailResult,
    RiskAssessment,
    RiskLevel,
)


class _FixedAssessmentBackend(GuardrailBackend):
    """Test backend returning a predetermined RiskAssessment."""

    def __init__(self, assessment: RiskAssessment):
        self._assessment = assessment

    async def analyze(self, ctx):
        """Return the fixed assessment regardless of input."""
        _ = ctx
        return self._assessment


class _DummyGuardrail(BaseGuardrail):
    """Minimal concrete guardrail for exercising BaseGuardrail enforcement behavior."""

    DEFAULT_EVENTS = ["test_event"]

    def extract_context(self, event, *args, **kwargs) -> GuardrailContext:
        """Build a plain text context from event kwargs."""
        return GuardrailContext(
            content_type=GuardrailContentType.TEXT,
            content=str(kwargs.get("text", "")),
            event=str(event),
        )


def _risk(level: RiskLevel, *, has_risk: bool = True) -> RiskAssessment:
    """Create a RiskAssessment with the requested severity level."""
    return RiskAssessment(
        has_risk=has_risk,
        risk_level=level,
        risk_type="prompt_injection" if has_risk else None,
        confidence=0.9 if has_risk else 0.0,
    )


class TestGuardrailActionModeAndThreshold:
    """Verify BLOCK/WARN action modes, min_block_level filtering, and on_risk callbacks."""

    @pytest.mark.asyncio
    @staticmethod
    async def test_default_block_mode_preserves_existing_exceptions():
        """Default BLOCK mode with no threshold blocks LOW/HIGH with GuardrailError and CRITICAL with AbortError."""
        low_guardrail = _DummyGuardrail(backend=_FixedAssessmentBackend(_risk(RiskLevel.LOW)))
        with pytest.raises(GuardrailError):
            await low_guardrail._detect_callback("test_event", text="probe")  # pylint: disable=protected-access

        crit_guardrail = _DummyGuardrail(backend=_FixedAssessmentBackend(_risk(RiskLevel.CRITICAL)))
        with pytest.raises(AbortError):
            await crit_guardrail._detect_callback("test_event", text="attack")  # pylint: disable=protected-access

    @pytest.mark.asyncio
    @staticmethod
    async def test_warn_mode_allows_all_risk_levels_and_invokes_sync_hook():
        """WARN mode never raises even for CRITICAL risks and calls sync on_risk hook."""
        observed = []

        def record(event, result: GuardrailResult):
            observed.append((event, result.risk_level, result.risk_type))

        for level in (RiskLevel.LOW, RiskLevel.HIGH, RiskLevel.CRITICAL):
            guardrail = _DummyGuardrail(
                backend=_FixedAssessmentBackend(_risk(level)),
                action=GuardrailAction.WARN,
                on_risk=record,
            )
            await guardrail._detect_callback("test_event", text="payload")  # pylint: disable=protected-access

        assert observed == [
            ("test_event", RiskLevel.LOW, "prompt_injection"),
            ("test_event", RiskLevel.HIGH, "prompt_injection"),
            ("test_event", RiskLevel.CRITICAL, "prompt_injection"),
        ]

    @pytest.mark.asyncio
    @staticmethod
    async def test_min_block_level_only_blocks_at_or_above_threshold():
        """min_block_level=HIGH allows LOW/MEDIUM with warning and blocks HIGH/CRITICAL."""
        seen_levels = []

        async def async_audit(event, result: GuardrailResult):
            _ = event
            seen_levels.append(result.risk_level)

        for allowed_level in (RiskLevel.LOW, RiskLevel.MEDIUM):
            guardrail = _DummyGuardrail(
                backend=_FixedAssessmentBackend(_risk(allowed_level)),
                action=GuardrailAction.BLOCK,
                min_block_level=RiskLevel.HIGH,
                on_risk=async_audit,
            )
            await guardrail._detect_callback("test_event", text="ok")  # pylint: disable=protected-access

        high_guardrail = _DummyGuardrail(
            backend=_FixedAssessmentBackend(_risk(RiskLevel.HIGH)),
            min_block_level=RiskLevel.HIGH,
            on_risk=async_audit,
        )
        with pytest.raises(GuardrailError):
            await high_guardrail._detect_callback("test_event", text="blocked")  # pylint: disable=protected-access

        crit_guardrail = _DummyGuardrail(
            backend=_FixedAssessmentBackend(_risk(RiskLevel.CRITICAL)),
            min_block_level=RiskLevel.HIGH,
            on_risk=async_audit,
        )
        with pytest.raises(AbortError):
            await crit_guardrail._detect_callback("test_event", text="aborted")  # pylint: disable=protected-access

        assert seen_levels == [RiskLevel.LOW, RiskLevel.MEDIUM, RiskLevel.HIGH, RiskLevel.CRITICAL]

    @pytest.mark.asyncio
    @staticmethod
    async def test_on_risk_not_invoked_for_safe_result():
        """Safe detections do not invoke on_risk or raise."""
        called = []
        guardrail = _DummyGuardrail(
            backend=_FixedAssessmentBackend(_risk(RiskLevel.SAFE, has_risk=False)),
            action=GuardrailAction.BLOCK,
            on_risk=lambda event, result: called.append((event, result)),
        )
        await guardrail._detect_callback("test_event", text="hello")  # pylint: disable=protected-access
        assert not called
