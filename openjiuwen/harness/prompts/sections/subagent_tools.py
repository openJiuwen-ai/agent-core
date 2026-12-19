# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Runtime subagent tools system prompt section for DeepAgent."""

from __future__ import annotations

from typing import TYPE_CHECKING, Dict, Optional

from openjiuwen.harness.prompts.sections import SectionName

if TYPE_CHECKING:
    from openjiuwen.harness.prompts.builder import PromptSection

SUBAGENT_SYSTEM_PROMPT_CN = (
    "用户或适用的 AGENTS.md、技能明确要求委派时，才把范围清晰、可以独立并行的任务交给常驻子 Agent。"
    "独立任务并行发起，分开写入范围。自己完成阻塞下一步的工作，同轮收齐并核验结果。"
)
SUBAGENT_SYSTEM_PROMPT_EN = (
    "Delegate independent work to persistent subagents only when the user or applicable "
    "AGENTS.md or skill instructions request delegation. Launch independent work together, "
    "separate write scopes, keep blocking work local and collect and verify the results in the same turn."
)

SUBAGENT_SYSTEM_PROMPT: Dict[str, str] = {
    "cn": SUBAGENT_SYSTEM_PROMPT_CN,
    "en": SUBAGENT_SYSTEM_PROMPT_EN,
}


def build_subagent_tools_system_prompt(language: str = "cn") -> str:
    return SUBAGENT_SYSTEM_PROMPT.get(language, SUBAGENT_SYSTEM_PROMPT["cn"])


def build_subagent_tools_section(
    language: str = "cn",
    extension_content: str | None = None,
) -> Optional["PromptSection"]:
    from openjiuwen.harness.prompts.builder import PromptSection

    content = build_subagent_tools_system_prompt(language)
    if extension_content and extension_content.strip():
        content = f"{content.rstrip()}\n\n{extension_content.strip()}\n"

    return PromptSection(
        name=SectionName.SUBAGENT_TOOLS,
        content={language: content},
        priority=81,
    )


__all__ = [
    "SUBAGENT_SYSTEM_PROMPT",
    "build_subagent_tools_section",
    "build_subagent_tools_system_prompt",
]
