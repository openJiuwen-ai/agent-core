"""Prompt-and-tool agents for brief, outline, content, design, edit plan, and edit."""

from openjiuwen.rsi.artifact_rsi.ppt_opt.agents.brief import create_ppt_brief_agent
from openjiuwen.rsi.artifact_rsi.ppt_opt.agents.content import build_content_instruction, create_ppt_content_agent
from openjiuwen.rsi.artifact_rsi.ppt_opt.agents.design import build_design_instruction, create_ppt_design_agent
from openjiuwen.rsi.artifact_rsi.ppt_opt.agents.edit import build_edit_instruction, create_ppt_edit_agent
from openjiuwen.rsi.artifact_rsi.ppt_opt.agents.edit_plan import build_edit_plan_instruction, create_ppt_edit_plan_agent
from openjiuwen.rsi.artifact_rsi.ppt_opt.agents.outline import build_outline_instruction, create_ppt_outline_agent

__all__ = [
    "build_content_instruction",
    "build_design_instruction",
    "build_edit_instruction",
    "build_edit_plan_instruction",
    "build_outline_instruction",
    "create_ppt_brief_agent",
    "create_ppt_content_agent",
    "create_ppt_design_agent",
    "create_ppt_edit_agent",
    "create_ppt_edit_plan_agent",
    "create_ppt_outline_agent",
]
