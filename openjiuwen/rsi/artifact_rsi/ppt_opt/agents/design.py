# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Design agent: write HTML slides, optionally using local PPT skills."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from openjiuwen.core.foundation.llm import Model
from openjiuwen.harness.rails import SysOperationRail
from openjiuwen.rsi.artifact_rsi.ppt_opt.assembly import assemble_ppt_agent
from openjiuwen.rsi.artifact_rsi.ppt_opt.agents.host_skill import PptSkillMount, resolve_ppt_skills
from openjiuwen.rsi.artifact_rsi.ppt_opt.html_pages import SLIDE_AUTHORING_RULES

_PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "design.md"
_MAX_ITERATIONS = 100


def create_ppt_design_agent(
    *,
    workspace: str | Path,
    model_config_ref: str | None = None,
    model: Model | None = None,
    skill_mount: PptSkillMount | None = None,
) -> Any:
    """Create the agent that turns brief, outline, and content into a deck."""
    mount = skill_mount if skill_mount is not None else resolve_ppt_skills()
    return assemble_ppt_agent(
        name="ppt_design",
        description="Builds a deck from a task spec, outline, and content cards.",
        system_prompt=_PROMPT_PATH.read_text(encoding="utf-8"),
        workspace=workspace,
        max_iterations=_MAX_ITERATIONS,
        model=model,
        model_config_ref=model_config_ref,
        rails=[SysOperationRail(), *([mount.rail()] if mount.root else [])],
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
    lines.append(SLIDE_AUTHORING_RULES)
    lines.append("有适用的已挂载 PPT 技能时，参考其中的单页排版做法。否则按内置 HTML 规则写页。不要自己转成 pptx。")
    return "\n".join(lines)


__all__ = ["build_design_instruction", "create_ppt_design_agent"]
