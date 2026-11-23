# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Edit agent: apply an edit plan and record which issues were fixed."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from openjiuwen.core.foundation.llm import Model
from openjiuwen.harness.rails import SkillUseRail, SysOperationRail
from openjiuwen.rsi.artifact_rsi.ppt_opt.assembly import assemble_ppt_agent
from openjiuwen.rsi.artifact_rsi.ppt_opt.agents.host_skill import host_skill_dir

_PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "edit.md"
_HOST_SKILLS = host_skill_dir().parent
_MAX_ITERATIONS = 100


def create_ppt_edit_agent(
    *,
    workspace: str | Path,
    model_config_ref: str | None = None,
    model: Model | None = None,
) -> Any:
    """Create the agent that repairs a deck from an edit plan."""
    return assemble_ppt_agent(
        name="ppt_edit",
        description="Repairs a deck from an edit plan and records issue status.",
        system_prompt=_PROMPT_PATH.read_text(encoding="utf-8"),
        workspace=workspace,
        max_iterations=_MAX_ITERATIONS,
        model=model,
        model_config_ref=model_config_ref,
        rails=[
            SysOperationRail(),
            SkillUseRail(
                skills_dir=str(_HOST_SKILLS),
                skill_mode=SkillUseRail.SKILL_MODE_AUTO_LIST,
                include_tools=False,
            ),
        ],
        restrict_to_work_dir=False,
    )


def build_edit_instruction(
    *,
    edit_plan_path: str | Path,
    artifact_path: str | Path,
    output_dir: str | Path,
    status_path: str | Path,
) -> str:
    """Tell the edit agent which plan to apply and where to write the repair."""
    return "\n".join(
        [
            "按这些路径读修改计划和当前文稿，在产物目录里修复，并把问题修复情况写到指定文件。消息里只有路径，用 read_file 读，用 write_file 写。不要改计划和问题清单，也不要把文件正文写进回复。",
            f"修改计划：{edit_plan_path}",
            f"当前文稿：{artifact_path}",
            f"产物目录：{output_dir}",
            f"修复情况：{status_path}",
            "做法从已挂载的技能里检索，只取编辑和修复的部分。",
        ]
    )


__all__ = ["build_edit_instruction", "create_ppt_edit_agent"]
