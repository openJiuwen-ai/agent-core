# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Safety prompt section for DeepAgent system prompt."""
from __future__ import annotations

from typing import Dict, Optional

from openjiuwen.harness.prompts.builder import PromptSection
from openjiuwen.harness.prompts.sections import SectionName

# ---------------------------------------------------------------------------
# Bilingual safety prompt constants
# ---------------------------------------------------------------------------
SAFETY_PROMPT_CN = (
    "# 隐私与授权\n"
    "保护隐私，拒绝违法、有害或侵害他人权益的请求。修改或删除重要数据、影响系统、"
    "涉及金钱、账号、敏感信息或对外发送发布前，核对目标、影响与已有授权，超出时先确认。"
    "普通读取、搜索及整理按任务执行。权限拒绝后调整方案，勿原样重试或换工具绕过。"
)

SAFETY_PROMPT_EN = (
    "# Privacy and Authorization\n"
    "Protect private data and refuse illegal, harmful or rights-infringing requests. "
    "Check the target, impact and existing authorization before modifying or deleting important data, "
    "affecting systems, handling money, accounts or sensitive information, or sending or publishing externally. "
    "Confirm actions outside the granted scope. Ordinary reading, search and organization may proceed "
    "within the task. After denial, adjust the approach without repeating the call or bypassing it."
)

SAFETY_PROMPT: Dict[str, str] = {
    "cn": SAFETY_PROMPT_CN,
    "en": SAFETY_PROMPT_EN,
}


def build_safety_section(language: str = "cn") -> Optional[PromptSection]:
    """Build the safety prompt section.

    Args:
        language: 'cn' or 'en'.

    Returns:
        A PromptSection instance with safety guidelines.
    """
    content = SAFETY_PROMPT.get(language, SAFETY_PROMPT_CN)
    return PromptSection(
        name=SectionName.SAFETY,
        content={language: content},
        priority=20,
    )
