# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""An evaluation report becomes an Edit Plan. Nothing left to change is an empty plan."""

from __future__ import annotations

import pytest

from openjiuwen.rsi.artifact_rsi.ppt_opt.optimizer import (
    EvaluationReport,
    OptimizerEditPlan,
    build_edit_plan,
    validate_edit_plan,
)
from openjiuwen.rsi.artifact_rsi.ppt_opt.optimizer.schema import OptimizerEdit, PlanTarget
from openjiuwen.rsi.artifact_rsi.ppt_opt.skill_adapter import build_modify_instruction


def _report(**overrides) -> EvaluationReport:
    data = {
        "evaluation_id": "eval-v2",
        "artifact_id": "ppt-v2",
        "overall": {
            "instruction_following": 92,
            "presentation_quality": 78,
            "total_score": 82.2,
            "ready_for_delivery": False,
        },
        "hard_constraints": [
            {
                "requirement_id": "HC-001",
                "requirement": "必须包含技术架构章节",
                "status": "pass",
                "evidence": "第 5 页包含技术架构",
                "affected_slides": [5],
            }
        ],
        "issues": [
            {
                "issue_id": "ISSUE-005",
                "category": "visual_design",
                "severity": "high",
                "scope": "slide",
                "affected_slides": [5],
                "description": "技术架构图层次不清晰",
                "evidence": "多个模块处于同一视觉层级",
                "impact": "降低架构的可理解性",
                "suggestion": "重新组织为分层架构图",
                "status": "open",
                "confidence": 0.91,
            }
        ],
    }
    data.update(overrides)
    return EvaluationReport.model_validate(data)


def test_a_passing_report_is_an_empty_plan() -> None:
    report = _report(
        overall={
            "instruction_following": 90,
            "presentation_quality": 90,
            "total_score": 90,
            "ready_for_delivery": True,
        },
        issues=[],
    )

    plan = build_edit_plan(report)

    assert plan.edits == []
    assert plan.source_issue_ids == []
    assert plan.base_artifact_id == "ppt-v2"
    assert plan.plan_id == "plan-eval-v2"


def test_a_low_score_with_nothing_to_edit_is_an_empty_plan() -> None:
    plan = build_edit_plan(_report(issues=[], hard_constraints=[]))

    assert plan.edits == []


def test_failed_constraint_plans_a_local_edit() -> None:
    report = _report(
        overall={
            "instruction_following": 90,
            "presentation_quality": 90,
            "total_score": 90,
            "ready_for_delivery": True,
        },
        issues=[],
        hard_constraints=[
            {
                "requirement_id": "HC-002",
                "requirement": "必须包含技术架构章节",
                "status": "fail",
                "affected_slides": [5],
            }
        ],
    )

    plan = build_edit_plan(report)

    assert plan.optimization_scope == "local"
    assert plan.base_artifact_id == "ppt-v2"
    assert plan.edits[0].target.slide == 5
    assert "技术架构" in plan.edits[0].instruction
    assert validate_edit_plan(plan) == []
    assert "第 5 页" in build_modify_instruction(plan.to_adapter_plan())


def test_open_issue_merges_same_slide_and_skips_closed_issues() -> None:
    report = _report(
        issues=[
            {
                "issue_id": "ISSUE-005",
                "category": "visual_design",
                "severity": "high",
                "scope": "slide",
                "affected_slides": [5],
                "description": "技术架构图层次不清晰",
                "suggestion": "重新组织为分层架构图",
                "status": "open",
            },
            {
                "issue_id": "ISSUE-008",
                "category": "slide_quality",
                "severity": "medium",
                "scope": "slide",
                "affected_slides": [5],
                "description": "文字过密",
                "suggestion": "提炼成三个结论",
                "status": "open",
            },
            {
                "issue_id": "ISSUE-001",
                "category": "visual_design",
                "severity": "high",
                "scope": "slide",
                "affected_slides": [2],
                "description": "已经修好",
                "suggestion": "不要再改",
                "status": "fixed",
            },
        ]
    )

    plan = build_edit_plan(report)

    assert [edit.target.slide for edit in plan.edits] == [5]
    assert plan.source_issue_ids == ["ISSUE-005", "ISSUE-008"]
    assert "分层架构图" in plan.edits[0].instruction
    assert "三个结论" in plan.edits[0].instruction


def test_low_issues_are_skipped_once_the_score_is_high_enough() -> None:
    report = _report(
        overall={
            "instruction_following": 90,
            "presentation_quality": 90,
            "total_score": 90,
            "ready_for_delivery": True,
        },
        issues=[
            {
                "issue_id": "ISSUE-009",
                "category": "visual_design",
                "severity": "low",
                "scope": "slide",
                "affected_slides": [3],
                "description": "页脚字号偏小",
                "suggestion": "把页脚放大一号",
                "status": "open",
            }
        ],
    )

    assert build_edit_plan(report).edits == []


def test_validate_rejects_a_plan_that_must_not_reach_the_skill() -> None:
    plan = OptimizerEditPlan(
        plan_id="plan-v9",
        base_artifact_id="ppt-v2",
        optimization_scope="local",
        objective="改两页",
        source_issue_ids=["ISSUE-005"],
        edits=[
            OptimizerEdit(
                edit_id="EDIT-001",
                target=PlanTarget(slide=5),
                action="revise",
                instruction="甲",
                acceptance_criteria=["清楚"],
            ),
            OptimizerEdit(
                edit_id="EDIT-001",
                target=PlanTarget(slide=5),
                action="revise",
                instruction="乙",
                acceptance_criteria=["清楚"],
            ),
        ],
        execution_mode="regenerate",
    )

    errors = validate_edit_plan(plan)

    assert "duplicate_edit:EDIT-001" in errors
    assert "conflicting_slide:5" in errors
    assert "regenerate_requires_global" in errors


def test_an_empty_plan_is_not_sent_to_the_skill() -> None:
    plan = build_edit_plan(
        _report(
            issues=[],
            overall={
                "instruction_following": 95,
                "presentation_quality": 95,
                "total_score": 95,
                "ready_for_delivery": True,
            },
        )
    )

    with pytest.raises(ValueError, match="empty edit plan"):
        plan.to_adapter_plan()
