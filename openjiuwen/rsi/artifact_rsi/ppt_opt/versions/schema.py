# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""One committed deck version and the result of the run that produced it."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def _required(value: str) -> str:
    text = value.strip()
    if not text:
        raise ValueError("value is required")
    return text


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
    """Result of one design or edit run that may commit a deck version."""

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


__all__ = ["ArtifactRecord", "ExecutionReport", "SkillResult", "UsageReport"]
