# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Task tool system prompt section for DeepAgent.

This module provides ONLY the system prompt section that tells the AI
how to use the task_tool. It does NOT contain tool registration metadata.

For tool registration metadata, see sections/tools/task_tool.py
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Dict, Optional

if TYPE_CHECKING:
    from openjiuwen.harness.prompts.builder import PromptSection

# ---------------------------------------------------------------------------
# Task system prompt (bilingual) - for system message injection
# ---------------------------------------------------------------------------
TASK_SYSTEM_PROMPT_EN = (
    "Route synchronous tasks to the available specialist. Include the objective, scope, constraints "
    "and expected output. Wait for the result and verify it before delivery."
)
TASK_SYSTEM_PROMPT_CN = (
    "同步工具按已挂载能力选路，填写目标、范围、限制和预期结果。等待结果并核验后交付。"
)

TASK_SYSTEM_PROMPT: Dict[str, str] = {
    "cn": TASK_SYSTEM_PROMPT_CN,
    "en": TASK_SYSTEM_PROMPT_EN,
}


# ---------------------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------------------
def build_task_system_prompt(language: str = "cn") -> str:
    """Get the task tool system prompt for the given language.

    This is used ONLY for system prompt injection, NOT for tool registration.

    Args:
        language: 'cn' or 'en'.

    Returns:
        Task system prompt text.
    """
    return TASK_SYSTEM_PROMPT.get(language, TASK_SYSTEM_PROMPT["cn"])


def build_task_section(
    language: str = "cn",
    extension_content: str | None = None,
    *,
    synchronous: bool = True,
    persistent: bool = False,
) -> Optional["PromptSection"]:
    """Assemble active delegation guidance under one heading."""
    from openjiuwen.harness.prompts.builder import PromptSection
    from openjiuwen.harness.prompts.sections.subagent_tools import build_subagent_tools_system_prompt

    heading = "# 子智能体使用规则" if language == "cn" else "# Subagent Usage Rules"
    parts = [heading]
    if persistent:
        parts.append(build_subagent_tools_system_prompt(language))
    if synchronous:
        parts.append(build_task_system_prompt(language).strip())
    if extension_content and extension_content.strip():
        parts.append(extension_content.strip())

    return PromptSection(
        name="subagent_delegation",
        content={language: "\n\n".join(parts)},
        priority=80,
        category="system_prompt",
    )
