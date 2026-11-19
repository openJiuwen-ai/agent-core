# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Confirmed brief for a new PPT before any outline or build."""

from __future__ import annotations

import json
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)
InputKind = Literal["topic", "material", "template", "edit"]
TemplateBranch = Literal["fill", "preset", "adapt", "fill-direct"]


class SlideCount(BaseModel):
    """Page count taken from the user. All empty means the user did not say."""

    model_config = ConfigDict(extra="forbid")

    target: int | None = Field(default=None, ge=1)
    min: int | None = Field(default=None, ge=1)
    max: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def _check_bounds(self) -> SlideCount:
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("slide_count.min cannot exceed slide_count.max")
        if self.target is not None and self.min is not None and self.target < self.min:
            raise ValueError("slide_count.target is below slide_count.min")
        if self.target is not None and self.max is not None and self.target > self.max:
            raise ValueError("slide_count.target is above slide_count.max")
        return self

    @property
    def stated(self) -> bool:
        return self.target is not None or self.min is not None or self.max is not None


class PptBrief(BaseModel):
    """Goal for one new deck, or the file and change for one edit."""

    model_config = ConfigDict(extra="forbid")

    input_kind: InputKind
    topic: str = ""
    audience: str = ""
    presentation_purpose: str = ""
    slide_count: SlideCount | None = None
    material_paths: list[str] = Field(default_factory=list)
    source_pptx: str = ""
    template_branch: TemplateBranch | None = None
    template_reason: str = ""
    hard_requirements: list[str] = Field(default_factory=list)
    visual_requirements: str = ""
    status: Literal["confirmed"] = "confirmed"

    @field_validator(
        "topic",
        "audience",
        "presentation_purpose",
        "source_pptx",
        "template_reason",
        "visual_requirements",
    )
    @classmethod
    def _strip_text(cls, value: str) -> str:
        return value.strip()

    @field_validator("material_paths", "hard_requirements")
    @classmethod
    def _strip_items(cls, value: list[str]) -> list[str]:
        return [item.strip() for item in value if item.strip()]

    @model_validator(mode="after")
    def _kind_fields(self) -> PptBrief:
        if self.input_kind != "template" and self.template_branch is not None:
            raise ValueError("template_branch is only for input_kind=template")
        if self.input_kind == "edit":
            if not self.source_pptx:
                raise ValueError("source_pptx is required for input_kind=edit")
        elif not self.topic:
            raise ValueError("topic is required")
        elif self.source_pptx:
            raise ValueError("source_pptx is only for input_kind=edit")
        if self.slide_count is not None and not self.slide_count.stated:
            self.slide_count = None
        return self


def load_json_object(text: str) -> dict:
    """Return the JSON object embedded in a model message."""
    payload = text.strip()
    fenced = _FENCE_RE.search(payload)
    if fenced:
        payload = fenced.group(1).strip()
    try:
        data = json.loads(payload)
    except json.JSONDecodeError:
        start = payload.find("{")
        end = payload.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("brief output is not JSON")
        data = json.loads(payload[start:end + 1])
    if not isinstance(data, dict):
        raise ValueError("brief output must be a JSON object")
    return data


def parse_ppt_brief(text: str) -> PptBrief:
    """Validate a model message that contains one brief."""
    return PptBrief.model_validate(load_json_object(text))


__all__ = ["PptBrief", "SlideCount", "load_json_object", "parse_ppt_brief"]
