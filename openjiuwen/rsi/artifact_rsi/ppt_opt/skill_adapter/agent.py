# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Deep agent that runs one generate or modify skill instruction."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from openjiuwen.core.foundation.llm import Model
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.harness.factory import create_deep_agent
from openjiuwen.harness.rails import SkillUseRail, SysOperationRail
from openjiuwen.rsi.artifact_rsi.ppt_opt.brief.agent import load_ppt_brief_model
from openjiuwen.rsi.artifact_rsi.ppt_opt.budget import budget_model, budget_vision_tools, current_budget
from openjiuwen.rsi.artifact_rsi.ppt_opt.skill_adapter.instructions import relay_skill_dir

_PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "skill.md"
_RELAY_SKILLS = relay_skill_dir().parent
_MAX_ITERATIONS = 100


def create_ppt_skill_agent(
    *,
    workspace: str | Path,
    model_config_ref: str | None = None,
    model: Model | None = None,
    tools: list[Any] | None = None,
    mcps: list[Any] | None = None,
    vision_model_config: Any | None = None,
) -> Any:
    """Create the agent that follows one skill instruction and writes a pptx."""
    resolved = model if model is not None else load_ppt_brief_model(model_config_ref or "")
    resolved = budget_model(resolved)
    work_dir = Path(workspace)
    work_dir.mkdir(parents=True, exist_ok=True)
    extra: dict[str, Any] = {"add_general_purpose_agent": True}
    if tools:
        extra["tools"] = list(tools)
    if mcps:
        extra["mcps"] = list(mcps)
    if vision_model_config is not None:
        if current_budget() is None:
            extra["vision_model_config"] = vision_model_config
        else:
            from openjiuwen.harness.tools.multimodal.vision import ImageOCRTool, VisualQuestionAnsweringTool

            existing = [
                tool
                for tool in extra.get("tools", [])
                if not isinstance(tool, (ImageOCRTool, VisualQuestionAnsweringTool))
            ]
            extra["tools"] = existing + budget_vision_tools(vision_model_config)
    return create_deep_agent(
        resolved,
        card=AgentCard(
            name="ppt_skill",
            description="Runs one pptx generate or modify instruction and writes the pptx.",
        ),
        system_prompt=_PROMPT_PATH.read_text(encoding="utf-8"),
        rails=[
            SysOperationRail(),
            SkillUseRail(
                skills_dir=str(_RELAY_SKILLS),
                skill_mode=SkillUseRail.SKILL_MODE_AUTO_LIST,
                include_tools=False,
                enabled_skills=["pptx-craft"],
            ),
        ],
        language="cn",
        enable_task_loop=False,
        restrict_to_work_dir=False,
        max_iterations=_MAX_ITERATIONS,
        workspace=str(work_dir),
        **extra,
    )


__all__ = ["create_ppt_skill_agent"]
