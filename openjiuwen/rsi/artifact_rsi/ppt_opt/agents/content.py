# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Content agent: search from an outline and write each page's content."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from openjiuwen.core.foundation.llm import Model
from openjiuwen.harness.rails import SysOperationRail
from openjiuwen.harness.tools.web import WebFreeSearchTool
from openjiuwen.rsi.artifact_rsi.ppt_opt.assembly import assemble_ppt_agent

_PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "content.md"
_MAX_ITERATIONS = 24


def create_ppt_content_agent(
    *,
    workspace: str | Path,
    model_config_ref: str | None = None,
    model: Model | None = None,
) -> Any:
    """Create the agent that turns an outline into per-page content."""
    return assemble_ppt_agent(
        name="ppt_content",
        description="Searches from an outline and writes the content for each page.",
        system_prompt=_PROMPT_PATH.read_text(encoding="utf-8"),
        workspace=workspace,
        max_iterations=_MAX_ITERATIONS,
        model=model,
        model_config_ref=model_config_ref,
        tools=[WebFreeSearchTool(language="cn", agent_id="ppt_content")],
        rails=[SysOperationRail()],
        restrict_to_work_dir=False,
    )


def build_content_instruction(
    *,
    outline_path: str | Path,
    brief_path: str | Path,
    output_path: str | Path,
) -> str:
    """Tell the content agent which outline to expand and where to write."""
    return "\n".join(
        [
            "按这些路径读大纲和任务说明，把内容卡片写到指定文件。消息里只有路径，用 read_file 读，用 write_file 写。不要改大纲和任务说明，也不要把文件正文写进回复。",
            f"大纲：{outline_path}",
            f"任务说明：{brief_path}",
            f"内容卡片：{output_path}",
        ]
    )


__all__ = ["build_content_instruction", "create_ppt_content_agent"]
