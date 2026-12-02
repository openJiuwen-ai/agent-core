# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Task-spec data for one deck. The brief agent lives in ``ppt_opt.agents``."""

from __future__ import annotations

import json
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


def load_json_object(text: str) -> dict:
    """Return the JSON object embedded in a model message."""
    payload = text.strip()
    fenced = _FENCE_RE.search(payload)
    if fenced:
        payload = fenced.group(1).strip()
    try:
        data = json.loads(payload)
    except json.JSONDecodeError as exc:
        start = payload.find("{")
        end = payload.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("brief output is not JSON") from exc
        data = json.loads(payload[start:end + 1])
    if not isinstance(data, dict):
        raise ValueError("brief output must be a JSON object")
    return data


class ContentScope(BaseModel):
    """What the deck should cover, emphasize, and leave out."""

    model_config = ConfigDict(extra="forbid")

    cover: list[str] = Field(default_factory=list)
    emphasis: list[str] = Field(default_factory=list)
    exclude: list[str] = Field(default_factory=list)

    @field_validator("cover", "emphasis", "exclude")
    @classmethod
    def _strip_items(cls, value: list[str]) -> list[str]:
        return [item.strip() for item in value if item.strip()]


class OutputConstraints(BaseModel):
    """Page count, duration, language, and speaker notes. Empty means unset."""

    model_config = ConfigDict(extra="forbid")

    slide_count: str = ""
    duration: str = ""
    language: str = ""
    speaker_notes: str = ""

    @field_validator("slide_count", "duration", "language", "speaker_notes")
    @classmethod
    def _strip_text(cls, value: str) -> str:
        return value.strip()


class PptTaskSpec(BaseModel):
    """Confirmed generation spec built from the initial request and one questionnaire round."""

    model_config = ConfigDict(extra="forbid")

    topic: str = ""
    presentation_goal: str = ""
    usage_scenario: str = ""
    audience: str = ""
    key_message: str = ""
    content_scope: ContentScope = Field(default_factory=ContentScope)
    narrative_structure: str = ""
    outline_requirements: list[str] = Field(default_factory=list)
    presentation_style: str = ""
    visual_style: str = ""
    output_constraints: OutputConstraints = Field(default_factory=OutputConstraints)
    reference_materials: list[str] = Field(default_factory=list)
    templates: list[str] = Field(default_factory=list)
    other_notes: str = ""

    @field_validator(
        "topic",
        "presentation_goal",
        "usage_scenario",
        "audience",
        "key_message",
        "narrative_structure",
        "presentation_style",
        "visual_style",
        "other_notes",
    )
    @classmethod
    def _strip_text(cls, value: str) -> str:
        return value.strip()

    @field_validator("outline_requirements", "reference_materials", "templates")
    @classmethod
    def _strip_items(cls, value: list[str]) -> list[str]:
        return [item.strip() for item in value if item.strip()]


_SPEC_FIELDS = {
    "topic",
    "presentation_goal",
    "usage_scenario",
    "audience",
    "key_message",
    "narrative_structure",
    "presentation_style",
    "visual_style",
    "outline_requirements",
    "reference_materials",
    "templates",
    "other_notes",
    "content_scope.cover",
    "content_scope.emphasis",
    "content_scope.exclude",
    "output_constraints.slide_count",
    "output_constraints.duration",
    "output_constraints.language",
    "output_constraints.speaker_notes",
}
_LIST_FIELDS = {
    "outline_requirements",
    "reference_materials",
    "templates",
    "content_scope.cover",
    "content_scope.emphasis",
    "content_scope.exclude",
}


def spec_field_value(spec: PptTaskSpec, field: str) -> str | list[str]:
    """Read one dotted spec field."""
    if field not in _SPEC_FIELDS:
        raise ValueError(f"unknown spec field: {field}")
    current: Any = spec
    for part in field.split("."):
        current = getattr(current, part)
    return current


def spec_field_filled(spec: PptTaskSpec, field: str) -> bool:
    """A field already taken from the user request should not be asked again."""
    value = spec_field_value(spec, field)
    if isinstance(value, list):
        return any(item.strip() for item in value)
    return bool(value.strip())


def parse_ppt_task(text: str) -> PptTaskSpec:
    """Validate a model message that contains one task specification."""
    return PptTaskSpec.model_validate(load_json_object(text))


def load_saved_brief(text: str) -> PptTaskSpec:
    """Load one task specification from disk."""
    return PptTaskSpec.model_validate(load_json_object(text))


__all__ = [
    "ContentScope",
    "OutputConstraints",
    "PptTaskSpec",
    "load_json_object",
    "load_saved_brief",
    "parse_ppt_task",
    "spec_field_filled",
    "spec_field_value",
]
