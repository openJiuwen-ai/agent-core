# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Outline agent: search, then write page type, title, and summary."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from openjiuwen.core.foundation.llm import Model
from openjiuwen.harness.rails import SysOperationRail
from openjiuwen.harness.tools.web import WebFreeSearchTool
from openjiuwen.rsi.artifact_rsi.ppt_opt.assembly import assemble_ppt_agent

_PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "outline.md"
_MAX_ITERATIONS = 16


def create_ppt_outline_agent(
    *,
    workspace: str | Path,
    model_config_ref: str | None = None,
    model: Model | None = None,
) -> Any:
    """Create the agent that turns a confirmed brief into an outline."""
    return assemble_ppt_agent(
        name="ppt_outline",
        description="Searches a confirmed brief and writes the deck outline.",
        system_prompt=_PROMPT_PATH.read_text(encoding="utf-8"),
        workspace=workspace,
        max_iterations=_MAX_ITERATIONS,
        model=model,
        model_config_ref=model_config_ref,
        tools=[WebFreeSearchTool(language="cn", agent_id="ppt_outline")],
        rails=[SysOperationRail()],
        restrict_to_work_dir=False,
    )


def build_outline_instruction(*, brief_path: str | Path, output_path: str | Path) -> str:
    """Tell the outline agent which task spec to read and where to write."""
    return "\n".join(
        [
            "按这个路径读任务说明，把大纲写到指定文件。消息里只有路径，用 read_file 读，用 write_file 写。不要改任务说明，也不要把文件正文写进回复。",
            f"任务说明：{brief_path}",
            f"大纲文件：{output_path}",
        ]
    )


__all__ = ["build_outline_instruction", "create_ppt_outline_agent"]
