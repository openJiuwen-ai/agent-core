# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""UnifiedTriggerGate: zero-LLM binary trigger gate with pluggable strategies."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Sequence

from openjiuwen.harness.rails.evolution.manager.module import EvolutionModule
from openjiuwen.harness.rails.evolution.manager.types import (
    GateDecision,
    ModuleTriggerSignal,
    TurnSignalSummary,
)

_BLOCKED_RUN_KINDS = frozenset({"background", "heartbeat", "cron"})


class TriggerGateStrategy(ABC):
    """Pluggable policy deciding whether to enqueue a single unified follow-up self-check."""

    @abstractmethod
    def evaluate(
        self,
        summary: TurnSignalSummary,
        signals: Sequence[ModuleTriggerSignal],
    ) -> GateDecision:
        """Return a binary GateDecision for the completed turn."""


class SignalUnionTriggerGate(TriggerGateStrategy):
    """Default zero-LLM strategy: logical OR of module signals plus fallback turn interval."""

    def __init__(
        self,
        *,
        fallback_interval: int = 5,
        trigger_on_execution_failure: bool = True,
    ) -> None:
        if fallback_interval < 1:
            raise ValueError("fallback_interval must be >= 1")
        self._fallback_interval = fallback_interval
        self._trigger_on_execution_failure = trigger_on_execution_failure

    @property
    def fallback_interval(self) -> int:
        return self._fallback_interval

    def evaluate(
        self,
        summary: TurnSignalSummary,
        signals: Sequence[ModuleTriggerSignal],
    ) -> GateDecision:
        reasons: list[str] = []
        for signal in signals:
            if signal.should_trigger:
                detail = f"{signal.module_id}:{signal.reason}" if signal.reason else signal.module_id
                reasons.append(detail)
        if self._trigger_on_execution_failure and summary.has_execution_failure:
            reasons.append("execution_failure")
        if summary.turns_since_last_check >= self._fallback_interval:
            reasons.append(f"fallback_interval:{self._fallback_interval}")
        if reasons:
            return GateDecision(should_trigger=True, reasons=tuple(reasons))
        return GateDecision(should_trigger=False, skipped_reason="no_trigger_signal")


class FixedIntervalTriggerGate(TriggerGateStrategy):
    """Optional fixed-interval fallback strategy."""

    def __init__(self, *, interval: int = 5) -> None:
        if interval < 1:
            raise ValueError("interval must be >= 1")
        self._interval = interval

    @property
    def interval(self) -> int:
        return self._interval

    def evaluate(
        self,
        summary: TurnSignalSummary,
        signals: Sequence[ModuleTriggerSignal],
    ) -> GateDecision:
        del signals
        if summary.turns_since_last_check >= self._interval:
            return GateDecision(
                should_trigger=True,
                reasons=(f"fixed_interval:{self._interval}",),
            )
        return GateDecision(should_trigger=False, skipped_reason="interval_not_reached")


class UnifiedTriggerGate:
    """Two-stage gating facade: blocks non-user/already-handled turns, then runs strategy.

    Under Decision D2 (standing compact routing prompt + fallback follow-up),
    if the main agent already handled evolution in-turn (by calling a
    SILENT_EXECUTE dispatch tool or proposing an ASK_BEFORE_RUN suggestion in
    its final reply), this gate suppresses the redundant fallback follow-up.
    """

    def __init__(self, strategy: TriggerGateStrategy | None = None) -> None:
        self._strategy: TriggerGateStrategy = strategy or SignalUnionTriggerGate()

    @property
    def strategy(self) -> TriggerGateStrategy:
        return self._strategy

    @strategy.setter
    def strategy(self, value: TriggerGateStrategy) -> None:
        self._strategy = value

    def evaluate(
        self,
        summary: TurnSignalSummary,
        modules: Sequence[EvolutionModule],
    ) -> GateDecision:
        """Evaluate whether the unified fallback follow-up should be enqueued."""
        enabled_modules = [module for module in modules if module.enabled]
        if not enabled_modules:
            return GateDecision(should_trigger=False, skipped_reason="no_enabled_modules")
        if summary.is_follow_up:
            for module in enabled_modules:
                module.on_blocked_turn(summary)
            return GateDecision(should_trigger=False, skipped_reason="follow_up_round")
        if summary.run_kind in _BLOCKED_RUN_KINDS:
            for module in enabled_modules:
                module.on_blocked_turn(summary)
            return GateDecision(should_trigger=False, skipped_reason=f"blocked_run_kind:{summary.run_kind}")

        # Decision D2: suppress fallback follow-up BEFORE consuming module trigger watermarks
        # when the main agent already acted in-turn, so unrelated modules keep their watermarks.
        if summary.silent_dispatched_modules:
            return GateDecision(should_trigger=False, skipped_reason="already_silent_dispatched")
        if summary.assistant_output and any(
            module.has_proposed_in_reply(summary.assistant_output) for module in enabled_modules
        ):
            return GateDecision(should_trigger=False, skipped_reason="already_proposed_in_reply")

        signals = [module.evaluate_trigger_signal(summary) for module in enabled_modules]
        return self._strategy.evaluate(summary, signals)


__all__ = [
    "FixedIntervalTriggerGate",
    "SignalUnionTriggerGate",
    "TriggerGateStrategy",
    "UnifiedTriggerGate",
]
