# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Turn one evaluation report into an Edit Plan, or an empty plan when nothing remains."""

from __future__ import annotations

from openjiuwen.rsi.artifact_rsi.ppt_opt.optimizer.plan import build_edit_plan
from openjiuwen.rsi.artifact_rsi.ppt_opt.optimizer.schema import (
    DecisionPolicy,
    EvaluationReport,
    OptimizerEditPlan,
)


def decide(
    report: EvaluationReport,
    policy: DecisionPolicy | None = None,
) -> OptimizerEditPlan:
    """Read the report. An empty plan means the deck is good enough, or nothing in it can be edited."""
    return build_edit_plan(report, policy or DecisionPolicy())


__all__ = ["decide"]
