# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Design agent: read the prepared files and follow a mounted skill to build the deck."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from openjiuwen.core.foundation.llm import Model
from openjiuwen.harness.rails import SkillUseRail, SysOperationRail
from openjiuwen.rsi.artifact_rsi.ppt_opt.assembly import assemble_ppt_agent
from openjiuwen.rsi.artifact_rsi.ppt_opt.agents.host_skill import host_skill_dir

_PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "design.md"
_HOST_SKILLS = host_skill_dir().parent
_MAX_ITERATIONS = 100


def create_ppt_design_agent(
    *,
    workspace: str | Path,
    model_config_ref: str | None = None,
    model: Model | None = None,
) -> Any:
    """Create the agent that turns brief, outline, and content into a deck."""
    return assemble_ppt_agent(
        name="ppt_design",
        description="Builds a deck from a task spec, outline, and content cards.",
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


def build_design_instruction(
    *,
    brief_path: str | Path,
    outline_path: str | Path,
    content_path: str | Path,
    output_dir: str | Path,
    extra_paths: dict[str, str | Path] | None = None,
) -> str:
    """Tell the design agent which files to read and where to write."""
    lines = [
        "按这些路径读文件，并在产物目录根下写成从 page-1.pptx.html 起连续编号的 HTML 页。消息里只有路径，用 read_file 读。不要改这些文件，也不要把文件正文写进回复。",
        f"任务说明：{brief_path}",
        f"大纲：{outline_path}",
        f"内容卡片：{content_path}",
        f"产物目录：{output_dir}",
    ]
    for label, path in (extra_paths or {}).items():
        lines.append(f"{label}：{path}")
    lines.append(
        "每一页只有一个 class 为 slide 的元素，可见，位于 (0, 0)，宽 1920px、高 1080px。"
        "若用 absolute 排版，包住内容的 section 等容器也必须有明确宽高（推荐铺满 1920×1080），"
        "禁止外层高度为 0。做法从已挂载的技能里检索，只取这一页里面怎么排。不要自己转成 pptx。"
    )
    return "\n".join(lines)


__all__ = ["build_design_instruction", "create_ppt_design_agent"]
