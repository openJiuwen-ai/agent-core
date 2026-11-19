"""Turn a Brief or an Edit Plan into a skill run, then one result."""

from openjiuwen.rsi.artifact_rsi.ppt_opt.skill_adapter.agent import create_ppt_skill_agent
from openjiuwen.rsi.artifact_rsi.ppt_opt.skill_adapter.execute import (
    agent_executor,
    edit,
    generate,
    modify,
    resolve_artifact,
)
from openjiuwen.rsi.artifact_rsi.ppt_opt.skill_adapter.instructions import (
    build_edit_instruction,
    build_generate_instruction,
    build_modify_instruction,
)
from openjiuwen.rsi.artifact_rsi.ppt_opt.skill_adapter.schema import EditPlan, SkillResult

__all__ = [
    "EditPlan",
    "SkillResult",
    "agent_executor",
    "create_ppt_skill_agent",
    "build_edit_instruction",
    "build_generate_instruction",
    "build_modify_instruction",
    "edit",
    "generate",
    "modify",
    "resolve_artifact",
]
