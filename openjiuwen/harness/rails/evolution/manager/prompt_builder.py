# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Dynamic prompt builder for unified evolution routing and fallback follow-ups."""

from __future__ import annotations

from typing import Sequence

from openjiuwen.harness.prompts.builder import PromptSection
from openjiuwen.harness.prompts.sections import SectionName
from openjiuwen.harness.rails.evolution.manager.types import (
    InteractionMode,
    ModuleRoutingProfile,
)

UNIFIED_EVOLUTION_FOLLOW_UP_TAG = "unified_evolution_self_check_followup"
NO_USER_OUTPUT_SENTINEL = "<NO_USER_OUTPUT/>"


def _is_english(language: str) -> bool:
    return str(language or "cn").strip().lower().startswith("en")


def _mode_label(mode: InteractionMode, language: str) -> str:
    if _is_english(language):
        return (
            "background silent execution"
            if mode == InteractionMode.SILENT_EXECUTE
            else "ask user before running"
        )
    return "后台静默执行" if mode == InteractionMode.SILENT_EXECUTE else "需用户确认"


class EvolutionPromptBuilder:
    """Assemble compact standing routing prompts and fallback follow-up messages."""

    def build_routing_section(
        self,
        profiles: Sequence[ModuleRoutingProfile],
        *,
        language: str = "cn",
        priority: int = 95,
        cn_profiles: Sequence[ModuleRoutingProfile] | None = None,
        en_profiles: Sequence[ModuleRoutingProfile] | None = None,
    ) -> PromptSection | None:
        """Build the unified standing routing PromptSection for active modules."""
        if not profiles and not cn_profiles and not en_profiles:
            return None
        ordered_cn = sorted(
            cn_profiles if cn_profiles is not None else profiles,
            key=lambda item: (item.priority, item.module_id),
        )
        ordered_en = sorted(
            en_profiles if en_profiles is not None else profiles,
            key=lambda item: (item.priority, item.module_id),
        )
        cn_text = self._render_standing_prompt(ordered_cn, language="cn")
        en_text = self._render_standing_prompt(ordered_en, language="en")
        return PromptSection(
            name=SectionName.UNIFIED_EVOLUTION_ROUTING,
            content={"cn": cn_text, "en": en_text},
            priority=priority,
        )

    @staticmethod
    def build_fallback_follow_up(
        profiles: Sequence[ModuleRoutingProfile],
        *,
        language: str = "cn",
    ) -> str:
        """Build the single merged fallback self-check follow-up prompt."""
        ordered = sorted(profiles, key=lambda item: (item.priority, item.module_id))
        has_silent = any(p.interaction_mode == InteractionMode.SILENT_EXECUTE for p in ordered)
        has_ask = any(p.interaction_mode == InteractionMode.ASK_BEFORE_RUN for p in ordered)

        if _is_english(language):
            lines = [
                "This runtime-inserted fallback evolution self-check is not a new user request.",
                'Review all enabled modules listed under "Online Evolution Routing Rules" in one pass:',
            ]
            step = 1
            if has_silent:
                lines.append(
                    f"{step}. If any background silent module applies, call its dispatch tool directly."
                )
                step += 1
            if has_ask:
                lines.append(
                    f"{step}. If any user-confirmed module applies, output only 1-2 concise sentences "
                    "merging the concrete reusable improvement(s) and confirmation question(s). "
                    "Never repeat the previous task answer or steps."
                )
                step += 1
            lines.append(
                f"{step}. If no user-facing question is needed (either only silent dispatch occurred "
                f"or no evolution is needed), your final reply must be strictly bare `{NO_USER_OUTPUT_SENTINEL}` "
                "with no extra characters, explanations, markdown fences, XML wrappers, or thought process."
            )
            body = "\n".join(lines)
        else:
            lines = [
                "这是运行时插入的保底演进自检，不是用户的新需求。",
                "请对照“在线演进路由规则”中的所有已启用模块做一次快速联合判断：",
            ]
            step = 1
            if has_silent:
                lines.append(
                    f"{step}. 若命中后台静默执行模块，直接调用其派发工具即可。"
                )
                step += 1
            if has_ask:
                lines.append(
                    f"{step}. 若命中需用户确认的模块，只输出 1~2 句简洁的合并追问（包含具体可复用要点与确认问题），"
                    "严禁复述上一轮任务正文或步骤。"
                )
                step += 1
            lines.append(
                f"{step}. 若本轮无需向用户追问（包括“仅完成了静默派发”或“完全无需演进”两种情况），"
                f"最终回复必须只输出裸 `{NO_USER_OUTPUT_SENTINEL}`，不要输出任何解释文字、思考过程、代码块或额外标签。"
            )
            body = "\n".join(lines)
        return f"<{UNIFIED_EVOLUTION_FOLLOW_UP_TAG}>\n{body}\n</{UNIFIED_EVOLUTION_FOLLOW_UP_TAG}>"

    @classmethod
    def _render_standing_prompt(
        cls,
        profiles: Sequence[ModuleRoutingProfile],
        *,
        language: str,
    ) -> str:
        has_silent = any(p.interaction_mode == InteractionMode.SILENT_EXECUTE for p in profiles)
        has_ask = any(p.interaction_mode == InteractionMode.ASK_BEFORE_RUN for p in profiles)

        if _is_english(language):
            lines = [
                "## Online Evolution Routing Rules",
                "",
                "You have the following online evolution modules enabled. Before finishing a substantive task turn, "
                "make one joint decision across all enabled modules (0, 1, or multiple modules may apply). "
                "Ignore casual chat, one-off parameters, and transient permission/network/environment failures. "
                "When no evolution applies, stay silent and never mention the self-check or internal judgment.",
                "",
                "### Enabled Modules",
            ]
            for profile in profiles:
                mode_tag = _mode_label(profile.interaction_mode, "en")
                lines.append(f"- **[{profile.module_id}] ({mode_tag})**: {profile.scope_summary}")
                if profile.when_to_trigger:
                    lines.append(f"  - Trigger: {profile.when_to_trigger}")
                if profile.when_to_skip:
                    lines.append(f"  - Skip: {profile.when_to_skip}")
                if profile.action_instruction:
                    lines.append(f"  - Action: {profile.action_instruction}")
            lines.extend(["", "### Execution And Output Contract"])
            rule_idx = 1
            if has_silent:
                lines.append(
                    f"{rule_idx}. **Silent modules (SILENT_EXECUTE)**: Invoke their dispatch tool directly before "
                    "finishing your reply; it returns immediately and runs in the background. Do not mention "
                    "background dispatches to the user."
                )
                rule_idx += 1
            if has_ask:
                lines.append(
                    f"{rule_idx}. **User-confirmed modules (ASK_BEFORE_RUN)**: When triggered (including when the "
                    "user explicitly states a reusable rule for future tasks), append only 1-2 concise sentences "
                    "at the end of your normal final reply. If multiple confirmed modules apply, merge them into "
                    "one concise suggestion stating the reusable point(s) and asking whether to proceed."
                )
                rule_idx += 1
                lines.append(
                    f"{rule_idx}. **Confirmation handoff**: Only invoke a confirmed module's execution tools or "
                    "subagent after your previous normal reply explicitly asked and the user clearly confirmed. "
                    "Refusal ends the suggestion; ambiguity or conflicting intent gets a minimal plain-text "
                    "clarification (never use interactive confirmation). Do not mix Skill creation confirmation "
                    "with Skill evolution confirmation."
                )
            return "\n".join(lines)

        lines = [
            "## 在线演进路由规则",
            "",
            "你已接入以下在线演进模块。每轮实质任务结束前，结合当前上下文一次性做联合判断（可同时命中 0 个、1 个或多个模块）；"
            "纯闲聊、一次性参数或临时权限/网络/环境故障直接忽略。不触发演进时保持静默，严禁提及自检或内部判断。",
            "",
            "### 已启用模块清单",
        ]
        for profile in profiles:
            mode_tag = _mode_label(profile.interaction_mode, "cn")
            lines.append(f"- **[{profile.module_id}]（{mode_tag}）**：{profile.scope_summary}")
            if profile.when_to_trigger:
                lines.append(f"  - 适用：{profile.when_to_trigger}")
            if profile.when_to_skip:
                lines.append(f"  - 排除：{profile.when_to_skip}")
            if profile.action_instruction:
                lines.append(f"  - 动作：{profile.action_instruction}")
        lines.extend(["", "### 执行与输出约定"])
        rule_idx = 1
        if has_silent:
            lines.append(
                f"{rule_idx}. **后台静默模块（SILENT_EXECUTE）**：命中时可在最终回复前直接调用对应派发工具，"
                "工具会瞬时返回并在后台执行；照常完成对用户的回答，不要向用户汇报后台派发动作。"
            )
            rule_idx += 1
        if has_ask:
            lines.append(
                f"{rule_idx}. **需用户确认模块（ASK_BEFORE_RUN）**：命中时（含用户当轮明确提出“以后都按此规则执行”），"
                "仅在普通最终回复末尾追加 1~2 句简明建议；若同时命中多个确认模块，合并为同一段简短追问，"
                "明确点出具体可复用要点并询问是否启动。"
            )
            rule_idx += 1
            lines.append(
                f"{rule_idx}. **确认后交接**：仅当上一条普通回复已明确询问且用户本轮肯定确认时，"
                "再调用对应演进工具或 SubAgent 执行；拒绝则自然结束，含糊或目标冲突时用普通文本最小澄清，"
                "不要使用交互式确认。创建确认与演进确认不可混用。"
            )
        return "\n".join(lines)


__all__ = [
    "EvolutionPromptBuilder",
    "NO_USER_OUTPUT_SENTINEL",
    "UNIFIED_EVOLUTION_FOLLOW_UP_TAG",
]
