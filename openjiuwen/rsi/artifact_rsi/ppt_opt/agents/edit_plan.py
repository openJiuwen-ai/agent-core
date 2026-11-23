# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Edit-plan agent: read unresolved issues and write one edit plan."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from openjiuwen.core.foundation.llm import Model
from openjiuwen.harness.rails import SysOperationRail
from openjiuwen.rsi.artifact_rsi.ppt_opt.assembly import assemble_ppt_agent

_PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "edit_plan.md"
_MAX_ITERATIONS = 12


def create_ppt_edit_plan_agent(
    *,
    workspace: str | Path,
    model_config_ref: str | None = None,
    model: Model | None = None,
) -> Any:
    """Create the agent that turns an unresolved issue list into an edit plan."""
    return assemble_ppt_agent(
        name="ppt_edit_plan",
        description="Reads unresolved issues and writes an edit plan.",
        system_prompt=_PROMPT_PATH.read_text(encoding="utf-8"),
        workspace=workspace,
        max_iterations=_MAX_ITERATIONS,
        model=model,
        model_config_ref=model_config_ref,
        rails=[SysOperationRail()],
        restrict_to_work_dir=False,
    )


def build_edit_plan_instruction(
    *,
    issue_list_path: str | Path,
    artifact_path: str | Path,
    output_path: str | Path,
) -> str:
    """Tell the edit-plan agent which files to read and where to write the plan."""
    return "\n".join(
        [
            "按这些路径读未解决的问题清单和当前文稿，把修改计划写到指定文件。消息里只有路径，用 read_file 读，用 write_file 写。不要改这两份输入，也不要把文件正文写进回复。",
            f"问题清单：{issue_list_path}",
            f"当前文稿：{artifact_path}",
            f"修改计划：{output_path}",
        ]
    )


__all__ = ["build_edit_plan_instruction", "create_ppt_edit_plan_agent"]
