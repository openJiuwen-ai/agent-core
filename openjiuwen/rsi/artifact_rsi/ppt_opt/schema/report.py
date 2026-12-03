# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Evaluation report and the edit plan an agent writes from unresolved issues."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_serializer

IssueStatus = Literal["open", "planned", "fixed", "rejected", "regressed", "resolved"]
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


DimensionScore = Annotated[float, Field(ge=0, le=10)]


class GradeScores(BaseModel):
    model_config = ConfigDict(extra="forbid")

    comprehensiveness: DimensionScore | None
    insight: DimensionScore | None
    instruction_following: DimensionScore | None
    readability: DimensionScore | None
    layout_aesthetics: DimensionScore | None = None
    visual_text_consistency: DimensionScore | None = None
    fixed_probes: DimensionScore | None = None


class GradeObservation(BaseModel):
    score: DimensionScore
    reason: str
    affected_slides: list[int]


class GradeCriterion(BaseModel):
    criterion_id: str
    criterion: str
    weight: float
    score: DimensionScore | None
    reason: str
    affected_slides: list[int]
    page_scores: list[GradeObservation] = Field(default_factory=list)


class GradeDimension(BaseModel):
    weight: float
    criteria: list[GradeCriterion]


class GradeReport(BaseModel):
    status: Literal["complete", "incomplete"]
    rubric_version: str
    rubric_path: str
    rubric_sha256: str | None
    dimensions: dict[str, GradeDimension] = Field(default_factory=dict)
    errors: dict[str, str] = Field(default_factory=dict)


class ProbeJudgment(BaseModel):
    status: Literal["passed", "failed", "incomplete"]
    reason: str
    evidence: str = ""
    affected_slides: list[int] = Field(default_factory=list)
    severities: list[str] = Field(default_factory=list)


class ScoredProbe(ProbeJudgment):
    probe_id: str
    dimension: str
    parts: list[ProbeJudgment] = Field(default_factory=list)


class ProbeTally(BaseModel):
    passed: int
    total: int


class ProbeGradeReport(BaseModel):
    status: Literal["complete", "incomplete"]
    scoring_method: Literal["probe_pass_rate", "probe_part_score"] = "probe_part_score"
    probe_file: str
    probe_sha256: str | None
    scoring_sha256: str | None
    dynamic: ProbeTally
    fixed: ProbeTally
    probes: list[ScoredProbe]
    errors: dict[str, str] = Field(default_factory=dict)
    deduplication_status: Literal["completed", "not_needed", "failed"] = "not_needed"
    deduplication_error: str = ""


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
    tracking_key: str = ""
    source_probe: str = ""
    confirmed: bool = True
    verification: str = ""
    verification_target: dict = Field(default_factory=dict)
    resolved_in: str | None = None
    change: Literal["new", "continued", "resolved", "reopened"] | None = None
    source_probes: list[str] = Field(default_factory=list)
    supporting_evidence: list[str] = Field(default_factory=list)
    tracking_aliases: list[str] = Field(default_factory=list)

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
    overall: OverallScore | GradeScores
    total_score: float | None = Field(default=None, ge=0, le=100)
    ready_for_delivery: bool | None = None
    ppt_bench: ProbeGradeReport | GradeReport | None = None
    hard_constraints: list[HardConstraintResult] = Field(default_factory=list)
    issues: list[Issue] = Field(default_factory=list)
    regression_check: RegressionCheck = Field(default_factory=RegressionCheck)
    coverage_complete: bool = True
    visual_coverage_complete: bool | None = None
    score_is_measured: bool = True
    recommended_next_action: str = ""
    tracking_version: int | None = None
    native_reports: dict[str, str] = Field(default_factory=dict)
    regression_slides: list[int] = Field(default_factory=list)

    @property
    def comparison_score(self) -> float | None:
        return self.overall.total_score if isinstance(self.overall, OverallScore) else self.total_score

    @property
    def delivery_ready(self) -> bool:
        if isinstance(self.overall, OverallScore):
            return self.overall.ready_for_delivery
        return self.ready_for_delivery is True

    @property
    def scoring_identity(self) -> str | None:
        if isinstance(self.ppt_bench, ProbeGradeReport):
            return self.ppt_bench.scoring_sha256
        return self.ppt_bench.rubric_sha256 if self.ppt_bench else None

    @model_serializer(mode="wrap")
    def _serialize(self, handler):
        result = handler(self)
        if isinstance(self.overall, OverallScore):
            for field in ("total_score", "ready_for_delivery", "ppt_bench"):
                result.pop(field, None)
        elif not isinstance(self.ppt_bench, ProbeGradeReport) and self.overall.fixed_probes is None:
            result["overall"].pop("fixed_probes", None)
        if isinstance(self.overall, GradeScores):
            for field in ("layout_aesthetics", "visual_text_consistency"):
                if field not in self.overall.model_fields_set:
                    result["overall"].pop(field, None)
        return result

    @field_validator("evaluation_id", "artifact_id", "recommended_next_action")
    @classmethod
    def _text(cls, value: str) -> str:
        return value.strip()


class PlanTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slide: int | None = Field(default=None, ge=1)
    element_ids: list[str] = Field(default_factory=list)


class OptimizerEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    edit_id: str
    target: PlanTarget
    action: str
    instruction: str
    acceptance_criteria: list[str] = Field(min_length=1)
    priority: IssueSeverity = "medium"
    source_issue_ids: list[str] = Field(default_factory=list)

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

    @field_validator("source_issue_ids")
    @classmethod
    def _issue_ids(cls, value: list[str]) -> list[str]:
        return _clean_items(value)


class PlanValidation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rerender_required: bool = True
    reevaluate_required: bool = True
    must_pass_hard_constraints: bool = True


class OptimizerEditPlan(BaseModel):
    """Edit plan written for one evaluation. Empty edits means nothing further to change."""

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


__all__ = [
    "EvaluationReport",
    "HardConstraintResult",
    "Issue",
    "OptimizerEdit",
    "OptimizerEditPlan",
    "OverallScore",
    "PlanValidation",
    "RegressionCheck",
]
