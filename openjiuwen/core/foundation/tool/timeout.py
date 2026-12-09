# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Validated tool timeout settings shared by registration and execution."""

import os
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_serializer

DEFAULT_TOOL_CALL_TIMEOUT: float = float(os.getenv("DEFAULT_TOOL_CALL_TIMEOUT", 300.0))
CallTimeout = Annotated[float, Field(gt=0, allow_inf_nan=False)] | None


class ToolCallTimeouts(BaseModel):
    """Per-tool overrides; absent entries retain the tool's declared budget."""

    model_config = ConfigDict(extra="forbid")
    tools: dict[str, CallTimeout] = Field(default_factory=dict)
    mcp: dict[str, dict[str, CallTimeout]] = Field(default_factory=dict)


class SubagentTimeouts(BaseModel):
    """Optional per-type deadlines; omitted fields retain runtime defaults."""

    model_config = ConfigDict(extra="forbid")
    task_timeout_s: CallTimeout = None
    turn_timeout_s: CallTimeout = None

    @model_serializer(mode="wrap")
    def serialize_explicit_deadlines(self, handler):
        # A normal Spec round-trip must not turn an omitted default into an
        # explicit null (which requests the framework hard-limit fallback).
        return {key: value for key, value in handler(self).items() if key in self.model_fields_set}


def resolve_subagent_timeout(parent, subagent_type: str, field: str, default: float) -> float:
    """Resolve a per-type deadline, preserving omission versus explicit None."""
    config = getattr(parent, "deep_config", None)
    settings = getattr(config, "subagent_timeouts", {})
    entry = settings.get(subagent_type) if isinstance(settings, dict) else None
    if entry is None:
        return default
    entry = SubagentTimeouts.model_validate(entry)
    if field not in entry.model_fields_set:
        return default
    value = getattr(entry, field)
    if value is None:
        from openjiuwen.core.single_agent.ability_manager import MAX_TOOL_CALL_TIMEOUT_HARD_LIMIT

        return MAX_TOOL_CALL_TIMEOUT_HARD_LIMIT
    return value
