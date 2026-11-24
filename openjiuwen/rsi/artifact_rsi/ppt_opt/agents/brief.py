# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Brief agent: confirm a new deck, then stop."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from openjiuwen.core.foundation.llm import Model
from openjiuwen.harness.rails import SysOperationRail
from openjiuwen.rsi.artifact_rsi.ppt_opt.assembly import assemble_ppt_agent

_PROMPTS = Path(__file__).resolve().parent / "prompts"
_MAX_ITERATIONS = 16


def create_ppt_brief_agent(
    *,
    workspace: str | Path,
    model_config_ref: str | None = None,
    model: Model | None = None,
) -> Any:
    """Create the agent that extracts a task spec and one round of questions."""
    return assemble_ppt_agent(
        name="ppt_brief",
        description="Extracts a PPT task spec and the questions still needed.",
        system_prompt=(_PROMPTS / "questionnaire.md").read_text(encoding="utf-8"),
        workspace=workspace,
        max_iterations=_MAX_ITERATIONS,
        model=model,
        model_config_ref=model_config_ref,
        tools=[],
        rails=[SysOperationRail()],
        restrict_to_work_dir=False,
    )


__all__ = ["create_ppt_brief_agent"]
