# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""
Admission of proposed updates: decide whether an evaluated update replaces the version Trainer keeps.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, List

from openjiuwen.agent_evolving.dataset import EvaluatedCase


@dataclass(frozen=True)
class AdmissionDecision:
    """Verdict on one proposed update; reason is logged and, if nothing was accepted, passed to callbacks."""

    accepted: bool
    reason: str = ""


AdmissionFn = Callable[[List[EvaluatedCase], List[EvaluatedCase]], AdmissionDecision]
"""(validation results of the kept version, validation results of the proposed one) -> decision."""


def require_higher_mean_score(current: List[EvaluatedCase], proposed: List[EvaluatedCase]) -> AdmissionDecision:
    """Accept only when the mean validation score strictly improves."""
    before = sum(case.score for case in current) / len(current) if current else 0.0
    after = sum(case.score for case in proposed) / len(proposed) if proposed else 0.0
    return AdmissionDecision(after > before, f"mean validation score {before:.4f} -> {after:.4f}")
