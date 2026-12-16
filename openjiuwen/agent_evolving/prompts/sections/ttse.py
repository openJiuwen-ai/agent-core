# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Standing TTSE self-check protocol and the periodic follow-up reminder."""

from __future__ import annotations

TTSE_REVIEW_FOLLOWUP_TAG = "auto_ttse_evolution_review_followup"
TTSE_COMMIT_TOOL_NAME = "commit_ttse_induction"

TTSE_REVIEW_PROTOCOL_CN = """## TTSE 自检

### 目标与边界

只判断本轮是否有可写入 TTSE 经验库的环境事实（FACT）或能力选择提示（TIP）。
不创建 Skill，不改写 Skill 正文，不把属于某个已有 Skill 的步骤、门禁或排障写成 FACT/TIP。
自检不得打断任务。没有可复用更新时自然回复，不提自检或内部判断。

### 值得写入

- 环境事实：接口约束、文件格式、路径或权限方面以后仍成立的前提。
- 能力选择：哪类任务应先用哪个工具，或应采用哪种稳定调用方式。

### 不写入

- 当前会话、某一次错误字符串、临时任务参数。
- 经验库里已经有的规则。
- 某个已有 Skill 的流程、确认门禁或排障步骤。

### 命中之后

有可复用的 FACT 或 TIP 时，当轮调用 commit_ttse_induction，直接写入经验库。
不要询问用户是否写入，也不要改用交互式确认。"""

TTSE_REVIEW_PROTOCOL_EN = """## TTSE Self-Check

### Purpose And Boundaries

Judge only whether this round has an environment fact (FACT) or a capability-selection hint (TIP)
worth writing to the TTSE bank. Do not create a Skill, rewrite a Skill body, or store a step, gate,
or troubleshooting path that belongs to an existing Skill. Never interrupt the current task.
When nothing reusable was learned, reply naturally without mentioning the self-check or internal judgment.

### Worth Writing

- Environment facts: interface constraints, file formats, paths, or permission preconditions that will still hold.
- Capability selection: which tool to use first for a class of tasks, or which calling pattern is the stable one.

### Do Not Write

- The current session, a one-off error string, or temporary task parameters.
- A rule the bank already contains.
- A workflow, confirmation gate, or troubleshooting step owned by an existing Skill.

### After A Hit

When a reusable FACT or TIP exists, call commit_ttse_induction in this turn and write the bank directly.
Do not ask the user for permission and do not use an interactive confirmation."""

TTSE_REVIEW_FOLLOWUP_CN = (
    "这是运行时插入的 TTSE 自检，不是用户的新需求。\n"
    "参考常驻 TTSE 自检规则，只判断本轮是否有可复用的环境事实（FACT）或能力选择提示（TIP）。\n"
    "如果有，当轮调用 commit_ttse_induction，直接写入经验库，不要询问用户。\n"
    "如果没有，自然回复，不提本提醒或内部判断。"
)

TTSE_REVIEW_FOLLOWUP_EN = (
    "This runtime-inserted TTSE self-check is not a new user request.\n"
    "Follow the standing TTSE self-check and judge only whether this round has a reusable "
    "environment fact (FACT) or capability-selection hint (TIP).\n"
    "If it does, call commit_ttse_induction in this turn and write the bank directly. Do not ask the user.\n"
    "Otherwise reply naturally without mentioning this reminder or the internal judgment."
)


def ttse_review_followup_prompt(language: str = "cn") -> str:
    """Return the tagged follow-up inserted every review interval."""
    body = TTSE_REVIEW_FOLLOWUP_EN if str(language or "").lower().startswith("en") else TTSE_REVIEW_FOLLOWUP_CN
    return f"<{TTSE_REVIEW_FOLLOWUP_TAG}>\n{body}\n</{TTSE_REVIEW_FOLLOWUP_TAG}>"


__all__ = [
    "TTSE_COMMIT_TOOL_NAME",
    "TTSE_REVIEW_FOLLOWUP_CN",
    "TTSE_REVIEW_FOLLOWUP_EN",
    "TTSE_REVIEW_FOLLOWUP_TAG",
    "TTSE_REVIEW_PROTOCOL_CN",
    "TTSE_REVIEW_PROTOCOL_EN",
    "ttse_review_followup_prompt",
]
