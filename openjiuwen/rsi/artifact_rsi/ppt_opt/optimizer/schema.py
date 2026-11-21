# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Evaluation report, iteration state, and the Edit Plan the optimizer owns."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from openjiuwen.rsi.artifact_rsi.ppt_opt.skill_adapter.schema import (
    EditPlan,
    EditTarget,
    PlanEdit,
)

IssueStatus = Literal["open", "planned", "fixed", "rejected", "regressed"]
IssueSeverity = Literal["critical", "high", "medium", "low"]
IssueScope = Literal["element", "slide", "section", "global"]
ExecutionMode = Literal["modify_existing", "regenerate"]


def _required(value: str) -> str:
    text = value.strip()
    if not text:
        raise ValueError("value is required")
    return text


def _clean_items(value: list[str]) -> list[str]:
    return [item.strip() for item in value if item.strip()]


class OverallScore(BaseModel):
    model_config = ConfigDict(extra="ignore")

    instruction_following: float = Field(ge=0, le=100)
    presentation_quality: float = Field(ge=0, le=100)
    total_score: float = Field(ge=0, le=100)
    ready_for_delivery: bool = False


class HardConstraintResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    requirement_id: str
    requirement: str
    status: Literal["pass", "fail", "uncertain"]
    evidence: str = ""
    affected_slides: list[int] = Field(default_factory=list)

    @field_validator("requirement_id", "requirement", "evidence")
    @classmethod
    def _text(cls, value: str) -> str:
        return value.strip()


class Issue(BaseModel):
    model_config = ConfigDict(extra="ignore")

    issue_id: str
    category: str
    severity: IssueSeverity
    scope: IssueScope = "slide"
    affected_slides: list[int] = Field(default_factory=list)
    description: str
    evidence: str = ""
    impact: str = ""
    suggestion: str = ""
    status: IssueStatus = "open"
    confidence: float | None = Field(default=None, ge=0, le=1)

    @field_validator("issue_id", "category", "description", "evidence", "impact", "suggestion")
    @classmethod
    def _text(cls, value: str) -> str:
        return value.strip()


class RegressionCheck(BaseModel):
    model_config = ConfigDict(extra="ignore")

    passed: bool = True
    regressions: list[str] = Field(default_factory=list)

    @field_validator("regressions")
    @classmethod
    def _items(cls, value: list[str]) -> list[str]:
        return _clean_items(value)


class EvaluationReport(BaseModel):
    """One evaluator result for the current artifact."""

    model_config = ConfigDict(extra="ignore")

    evaluation_id: str
    artifact_id: str
    overall: OverallScore
    hard_constraints: list[HardConstraintResult] = Field(default_factory=list)
    issues: list[Issue] = Field(default_factory=list)
    regression_check: RegressionCheck = Field(default_factory=RegressionCheck)
    coverage_complete: bool = True
    visual_coverage_complete: bool | None = None
    score_is_measured: bool = True
    recommended_next_action: str = ""

    @field_validator("evaluation_id", "artifact_id", "recommended_next_action")
    @classmethod
    def _text(cls, value: str) -> str:
        return value.strip()


class DecisionPolicy(BaseModel):
    """Score at which the report counts as good enough."""

    model_config = ConfigDict(extra="forbid")

    quality_target: float = Field(default=85, ge=0, le=100)


class PlanTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slide: int = Field(ge=1)
    element_ids: list[str] = Field(default_factory=list)


class OptimizerEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    edit_id: str
    target: PlanTarget
    action: str
    instruction: str
    acceptance_criteria: list[str] = Field(min_length=1)
    priority: IssueSeverity = "medium"

    @field_validator("edit_id", "action", "instruction")
    @classmethod
    def _text(cls, value: str) -> str:
        return _required(value)

    @field_validator("acceptance_criteria")
    @classmethod
    def _criteria(cls, value: list[str]) -> list[str]:
        cleaned = _clean_items(value)
        if not cleaned:
            raise ValueError("acceptance_criteria is required")
        return cleaned


class PlanValidation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rerender_required: bool = True
    reevaluate_required: bool = True
    must_pass_hard_constraints: bool = True


class OptimizerEditPlan(BaseModel):
    """Edit Plan taken from one report. Empty edits means nothing further to change."""

    model_config = ConfigDict(extra="forbid")

    plan_id: str
    base_artifact_id: str
    optimization_scope: Literal["local", "global"] = "local"
    objective: str = ""
    source_issue_ids: list[str] = Field(default_factory=list)
    edits: list[OptimizerEdit] = Field(default_factory=list)
    execution_mode: ExecutionMode = "modify_existing"
    validation: PlanValidation = Field(default_factory=PlanValidation)

    @field_validator("plan_id", "base_artifact_id")
    @classmethod
    def _text(cls, value: str) -> str:
        return _required(value)

    @field_validator("objective")
    @classmethod
    def _objective(cls, value: str) -> str:
        return value.strip()

    @field_validator("source_issue_ids")
    @classmethod
    def _items(cls, value: list[str]) -> list[str]:
        return _clean_items(value)

    def to_adapter_plan(self) -> EditPlan:
        """Drop optimizer-only fields. An empty plan is not sent to the skill."""
        if not self.edits:
            raise ValueError("empty edit plan")
        return EditPlan(
            plan_id=self.plan_id,
            optimization_scope=self.optimization_scope,
            edits=[
                PlanEdit(
                    edit_id=edit.edit_id,
                    target=EditTarget(slide=edit.target.slide),
                    instruction=edit.instruction,
                    acceptance_criteria=list(edit.acceptance_criteria),
                )
                for edit in self.edits
            ],
        )


__all__ = [
    "DecisionPolicy",
    "EvaluationReport",
    "HardConstraintResult",
    "Issue",
    "OptimizerEdit",
    "OptimizerEditPlan",
    "OverallScore",
    "PlanValidation",
    "RegressionCheck",
]
