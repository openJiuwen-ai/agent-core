# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Edit Plan accepted by modify, and the unified result of one skill run."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

OptimizationScope = Literal["local", "global"]


def _required(value: str) -> str:
    text = value.strip()
    if not text:
        raise ValueError("value is required")
    return text


class EditTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slide: int = Field(ge=1)


class PlanEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    edit_id: str
    target: EditTarget
    instruction: str
    acceptance_criteria: list[str] = Field(default_factory=list)

    @field_validator("edit_id", "instruction")
    @classmethod
    def _required_text(cls, value: str) -> str:
        return _required(value)

    @field_validator("acceptance_criteria")
    @classmethod
    def _criteria(cls, value: list[str]) -> list[str]:
        return [item.strip() for item in value if item.strip()]


class EditPlan(BaseModel):
    """Structured modify input. The adapter turns it into one instruction."""

    model_config = ConfigDict(extra="forbid")

    plan_id: str
    optimization_scope: OptimizationScope = "local"
    edits: list[PlanEdit] = Field(min_length=1)
    preserve: list[str] = Field(default_factory=list)

    @field_validator("plan_id")
    @classmethod
    def _plan_id(cls, value: str) -> str:
        return _required(value)

    @field_validator("preserve")
    @classmethod
    def _preserve(cls, value: list[str]) -> list[str]:
        return [item.strip() for item in value if item.strip()]


class ArtifactRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    artifact_id: str
    version: str
    file_uri: str
    format: Literal["pptx"] = "pptx"

    @field_validator("artifact_id", "version", "file_uri")
    @classmethod
    def _text(cls, value: str) -> str:
        return _required(value)


class ExecutionReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: str
    modified_slides: list[int] = Field(default_factory=list)
    preserved_slides: list[int] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)

    @field_validator("summary")
    @classmethod
    def _summary(cls, value: str) -> str:
        return _required(value)

    @field_validator("warnings")
    @classmethod
    def _warnings(cls, value: list[str]) -> list[str]:
        return [item.strip() for item in value if item.strip()]


class UsageReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tokens: int = Field(default=0, ge=0)
    runtime_seconds: int = Field(default=0, ge=0)


class SkillResult(BaseModel):
    """Unified generate and modify return."""

    model_config = ConfigDict(extra="forbid")

    request_id: str
    status: Literal["success", "failed"]
    artifact: ArtifactRecord | None = None
    execution: ExecutionReport
    usage: UsageReport = Field(default_factory=UsageReport)

    @field_validator("request_id")
    @classmethod
    def _request_id(cls, value: str) -> str:
        return _required(value)

    @model_validator(mode="after")
    def _success_has_artifact(self) -> SkillResult:
        if self.status == "success" and self.artifact is None:
            raise ValueError("a successful run returns an artifact")
        if self.status == "failed":
            self.artifact = None
        return self


class ExecutionRequest(BaseModel):
    """One skill run. The executor writes the pptx; the adapter checks it."""

    model_config = ConfigDict(extra="forbid")

    operation: Literal["generate", "edit", "modify"]
    instruction: str
    workspace: str
    output_pptx: str
    base_pptx: str = ""

    @field_validator("instruction", "workspace", "output_pptx")
    @classmethod
    def _text(cls, value: str) -> str:
        return _required(value)


class SkillOutcome(BaseModel):
    """What the skill run reports before the adapter normalizes it."""

    model_config = ConfigDict(extra="forbid")

    pptx_path: str = ""
    summary: str = ""
    warnings: list[str] = Field(default_factory=list)
    tokens: int = Field(default=0, ge=0)

    @field_validator("warnings")
    @classmethod
    def _warnings(cls, value: list[str]) -> list[str]:
        return [item.strip() for item in value if item.strip()]


__all__ = [
    "ArtifactRecord",
    "EditPlan",
    "EditTarget",
    "ExecutionReport",
    "ExecutionRequest",
    "PlanEdit",
    "SkillOutcome",
    "SkillResult",
    "UsageReport",
]
