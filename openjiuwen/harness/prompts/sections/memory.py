# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Memory prompt section for DeepAgent."""
from __future__ import annotations

from openjiuwen.harness.prompts.builder import PromptSection
from openjiuwen.harness.prompts.sections import SectionName


def build_memory_section(
    language: str = "cn",
    read_only: bool = False,
    is_proactive: bool = True,
    *,
    daily_content: bool = False,
) -> PromptSection:
    """Build the local memory policy for the current request."""
    if language == "cn":
        parts = ["# 记忆读写"]
        if is_proactive:
            parts.append(
                "涉及历史、偏好或续办时先查记忆。可主动保存长期事实，按身份、用户偏好、"
                    "长期事实和当天进展分别维护 IDENTITY.md、USER.md、MEMORY.md 和 "
                    "memory/daily_memory/YYYY-MM-DD.md。"
            )
        else:
            parts.append("仅在用户要求保存或任务依赖历史时使用记忆。")
        if daily_content:
            parts.append("今日、昨日的记录已随 daily_memory_context 提供，无需重复检索。")
        parts.append(
            "未知文件先用 memory_search，已知文件用 read_memory。依赖旧事实前先核验，"
            "以当前用户消息为准。写前查重，已有事实用 edit_memory 更新，新事实用 write_memory 追加。"
            "跳过用户禁止保存的内容、临时信息和可从当前文件直接获得的事实。"
        )
        if read_only:
            parts.append("本次只读，只使用检索和读取工具。")
    else:
        parts = ["# Memory Rules"]
        if is_proactive:
            parts.append(
                "Retrieve relevant memory for history, preferences or resumed tasks. Record durable facts "
                "when useful, separating agent identity, user preferences, lasting facts and daily progress "
                "into IDENTITY.md, USER.md, MEMORY.md and memory/daily_memory/YYYY-MM-DD.md respectively."
            )
        else:
            parts.append("Use memory when the user requests saving or the task depends on prior context.")
        if daily_content:
            parts.append("Today's and yesterday's records are in daily_memory_context; do not fetch them again.")
        parts.append(
            "Use memory_search when the file is unknown and read_memory for a known file. Verify old facts "
            "before using them and follow the current user message. Check for duplicates before writing. "
            "Update existing facts with edit_memory and append new facts with write_memory. Skip information "
            "the user forbids saving, temporary details and facts directly available in current files."
        )
        if read_only:
            parts.append("This run is read-only. Use only search and read tools.")
    return PromptSection(
        name=SectionName.MEMORY, content={language: "\n".join(parts)}, priority=50, category="memory",
    )


__all__ = ["build_memory_section"]
