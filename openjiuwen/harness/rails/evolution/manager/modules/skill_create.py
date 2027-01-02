# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SkillCreateModule: Skill creation capability adapted to EvolutionModule protocol."""

from __future__ import annotations

from collections import OrderedDict
import re
from typing import Any, Mapping

from openjiuwen.agent_evolving.signal.skill_creation import (
    SKILL_CREATION_SIGNAL_PROMPT_ELIGIBLE,
    SKILL_CREATION_SIGNAL_SKILL_TOOL_COVER,
    SkillCreationSignal,
    SkillCreationSignalDetector,
    SkillCreationWindowMetrics,
)
from openjiuwen.core.session import InteractiveInput
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
from openjiuwen.harness.rails.evolution.manager.module import EvolutionModule
from openjiuwen.harness.rails.evolution.manager.types import (
    InteractionMode,
    ModuleRoutingProfile,
    ModuleTriggerSignal,
    TrajectoryViewKind,
    TurnSignalSummary,
)

SKILL_CREATE_MODULE_ID = "skill_create"

_CREATION_ACTION_TERMS = (
    "创建",
    "新建",
    "沉淀",
    "固化为",
    "做成",
    "create",
    "creation",
    "capture",
)
_CREATION_SKILL_TERMS = ("skill", "技能")
_CREATION_INQUIRY_CUES = (
    "?",
    "？",
    "是否",
    "要不要",
    "需要我",
    "希望我",
    "要我",
    "可以帮你",
    "建议",
    "确认",
    "would you like",
    "should i",
    "do you want",
    "want me to",
    "shall i",
)
_CREATION_DEFINITIONAL_EXCLUSION_CUES = ("什么是", "what is ", "what are ")


def _extract_creation_tail_sentences(text: str) -> list[str]:
    lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    if not lines:
        return []
    tail = "\n".join(lines[-3:])[-360:]
    return [seg.strip() for seg in re.split(r"[。\n!！]+", tail) if seg.strip()]


class SkillCreateModule(EvolutionModule):
    """Unified EvolutionModule for suggesting creation of new reusable Skills.

    Reuses ``SkillCreationSignalDetector`` as a deterministic zero-LLM trigger
    signal source feeding ``UnifiedTriggerGate``, eliminating independent
    ``TrajectorySpanProcessor`` subscriptions and duplicate follow-ups.
    """

    def __init__(
        self,
        skills_dir: str = "",
        *,
        language: str = "cn",
        auto_trigger: bool = True,
        interaction_mode: InteractionMode = InteractionMode.ASK_BEFORE_RUN,
        enabled: bool = True,
    ) -> None:
        self._skills_dir = skills_dir
        self._language = str(language or "cn")
        self._auto_trigger = bool(auto_trigger)
        self._interaction_mode = interaction_mode
        self._enabled = bool(enabled)
        self._signal_detector = SkillCreationSignalDetector()
        self._max_tracked_sessions: int = 256
        self._skill_tool_seen_by_session: OrderedDict[str, bool] = OrderedDict()
        self._last_followed_tool_call_counts: OrderedDict[str, int] = OrderedDict()
        self._last_prompted_tool_totals: OrderedDict[str, tuple[int, int]] = OrderedDict()
        self._pending_prompted_metrics: OrderedDict[str, SkillCreationWindowMetrics] = OrderedDict()

    @staticmethod
    def _resolve_session_id(ctx: AgentCallbackContext | None) -> str:
        if ctx is None:
            return ""
        session = getattr(ctx, "session", None)
        if session is not None:
            getter = getattr(session, "get_session_id", None)
            if callable(getter):
                sid = getter()
                if sid:
                    return str(sid)
            sid = getattr(session, "session_id", None)
            if callable(sid):
                sid = sid()
            if sid:
                return str(sid)
        inputs = getattr(ctx, "inputs", None)
        cid = getattr(inputs, "conversation_id", None)
        return str(cid or "")

    def _set_bounded(self, store: OrderedDict[str, Any], key: str, value: Any) -> None:
        store[key] = value
        store.move_to_end(key)
        while len(store) > self._max_tracked_sessions:
            store.popitem(last=False)

    @property
    def module_id(self) -> str:
        return SKILL_CREATE_MODULE_ID

    @property
    def interaction_mode(self) -> InteractionMode:
        return self._interaction_mode

    @property
    def required_trajectory_view(self) -> TrajectoryViewKind:
        return TrajectoryViewKind.SESSION_WINDOW

    @property
    def enabled(self) -> bool:
        return self._enabled

    @enabled.setter
    def enabled(self, value: bool) -> None:
        self._enabled = bool(value)

    @property
    def auto_trigger(self) -> bool:
        return self._auto_trigger

    @auto_trigger.setter
    def auto_trigger(self, value: bool) -> None:
        self._auto_trigger = bool(value)

    def get_routing_profile(self, language: str = "cn") -> ModuleRoutingProfile:
        if str(language or self._language).lower().startswith("en"):
            return ModuleRoutingProfile(
                module_id=self.module_id,
                display_name="Skill Creation",
                interaction_mode=self._interaction_mode,
                scope_summary=(
                    "Capture only a new method reusable in future similar tasks when no existing Skill covers it "
                    "or can be evolved to cover it."
                ),
                when_to_trigger=(
                    "High-priority user intent: the user explicitly asks to remember, formalize, or reuse a new "
                    'workflow, check, standard, or troubleshooting method (e.g. "use this process for future xxx" '
                    'or "check xxx this way next time"; do not keyword-match mechanically), without requiring a '
                    "complex trace; OR this round produced a stable multi-step workflow, checklist, validation "
                    "standard, or reusable troubleshooting path."
                ),
                when_to_skip=(
                    "An existing Skill already covers or can be evolved to cover it; only current artifacts, task "
                    "parameters, session/PR facts exist; or a one-time permission/network/environment failure did "
                    "not yield a stable troubleshooting method."
                ),
                action_instruction=(
                    "Append 1-2 concise sentences at the end of your normal reply naming both the reusable method "
                    "and a direct question asking whether to create a Skill; only start Skill creation after clear "
                    "user confirmation. Creation confirmation is not Skill evolution confirmation."
                ),
                priority=20,
            )
        return ModuleRoutingProfile(
            module_id=self.module_id,
            display_name="技能沉淀创建",
            interaction_mode=self._interaction_mode,
            scope_summary=(
                "仅在无既有 Skill 覆盖（且不宜通过演进既有 Skill 承接）时，沉淀未来同类任务可复用的新方法。"
            ),
            when_to_trigger=(
                "高优先级用户意图：用户明确要求未来记住、固化或复用新流程、检查清单、标准或排障方法"
                "（等价语义如“以后遇到 xxx 按这个流程处理”或“下次做 xxx 时也这样检查”，勿机械匹配关键词），"
                "不要求复杂轨迹；或本轮形成了稳定的多步可复用流程、验证标准或可复用排障路径。"
            ),
            when_to_skip=(
                "已有 Skill 已覆盖或可通过演进承接；仅有当前产物、任务参数或 session/PR 一次性事实；"
                "单次权限/网络/环境/第三方故障未沉淀出稳定排障方法。"
            ),
            action_instruction=(
                "仅在普通最终回复末尾追加 1~2 句，同时包含具体可复用方法与是否创建新 Skill 的明确问题；"
                "仅在用户明确肯定确认后进入 Skill 创建流程；创建确认不等于 Skill 演进确认。"
            ),
            priority=20,
        )

    @staticmethod
    def _is_interrupt_resume_query(raw_query: Any) -> bool:
        if isinstance(raw_query, InteractiveInput):
            return True
        if isinstance(raw_query, str):
            stripped = raw_query.strip()
            return (
                stripped.startswith("user_inputs=")
                and ("raw_inputs=" in stripped or "interrupt_answers=" in stripped)
            )
        return False

    async def on_before_invoke(self, ctx: AgentCallbackContext) -> None:
        raw_query = getattr(getattr(ctx, "inputs", None), "query", None)
        if self._is_interrupt_resume_query(raw_query):
            return
        session_id = self._resolve_session_id(ctx)
        self._set_bounded(self._skill_tool_seen_by_session, session_id or "__default__", False)

    def evict_session(self, session_id: str) -> None:
        """Drop per-session creation watermarks and invoke flags."""
        if not session_id:
            return
        self._skill_tool_seen_by_session.pop(session_id, None)
        self._last_followed_tool_call_counts.pop(session_id, None)
        self._last_prompted_tool_totals.pop(session_id, None)
        self._pending_prompted_metrics.pop(session_id, None)

    async def aclose(
        self,
        *,
        timeout: float = 30.0,
        grace_timeout: float = 5.0,
    ) -> None:
        del timeout, grace_timeout
        self._skill_tool_seen_by_session.clear()
        self._last_followed_tool_call_counts.clear()
        self._last_prompted_tool_totals.clear()
        self._pending_prompted_metrics.clear()

    def on_blocked_turn(self, summary: TurnSignalSummary) -> None:
        """Advance raw tool-call watermark on blocked runs (follow-up/cron/heartbeat)."""
        trajectory = summary.session_trajectory
        if trajectory is None:
            return
        session_id = summary.session_id
        watermark = self._last_followed_tool_call_counts.get(session_id, 0)
        metrics = self._signal_detector.collect_metrics(
            trajectory,
            raw_tool_call_watermark=watermark,
        )
        self._refresh_watermark(session_id, metrics)

    async def on_turn_completed(self, summary: TurnSignalSummary) -> None:
        """Sync watermark when covered by skill_tool or when this reply already proposed creation."""
        if summary.is_follow_up or summary.run_kind in {"background", "heartbeat", "cron"}:
            return
        trajectory = summary.session_trajectory
        if trajectory is None:
            return
        session_id = summary.session_id
        watermark = self._last_followed_tool_call_counts.get(session_id, 0)
        metrics = self._signal_detector.collect_metrics(
            trajectory,
            raw_tool_call_watermark=watermark,
        )
        sess_key = session_id or "__default__"
        if summary.skill_tools_used:
            self._set_bounded(self._skill_tool_seen_by_session, sess_key, True)
        if self._skill_tool_seen_by_session.get(sess_key, False):
            self._refresh_watermark(session_id, metrics)
            return
        if summary.assistant_output and self.has_proposed_in_reply(summary.assistant_output):
            self._record_prompted_totals(session_id, metrics)
            self._refresh_watermark(session_id, metrics)

    def evaluate_trigger_signal(self, summary: TurnSignalSummary) -> ModuleTriggerSignal:
        if not self._auto_trigger:
            return ModuleTriggerSignal(module_id=self.module_id, should_trigger=False)

        trajectory = summary.session_trajectory
        if trajectory is None:
            return ModuleTriggerSignal(module_id=self.module_id, should_trigger=False)

        session_id = summary.session_id
        watermark = self._last_followed_tool_call_counts.get(session_id, 0)
        metrics = self._signal_detector.collect_metrics(
            trajectory,
            raw_tool_call_watermark=watermark,
        )
        signals = self._signal_detector.detect(
            trajectory,
            raw_tool_call_watermark=watermark,
            prompted_snapshot=self._last_prompted_tool_totals.get(session_id),
            metrics=metrics,
        )

        sess_key = session_id or "__default__"
        cover_signal = self._find_signal(signals, SKILL_CREATION_SIGNAL_SKILL_TOOL_COVER)
        if cover_signal is not None or summary.skill_tools_used:
            self._set_bounded(self._skill_tool_seen_by_session, sess_key, True)
        if self._skill_tool_seen_by_session.get(sess_key, False):
            self._refresh_watermark(session_id, metrics)
            return ModuleTriggerSignal(module_id=self.module_id, should_trigger=False)

        prompt_signal = self._find_signal(signals, SKILL_CREATION_SIGNAL_PROMPT_ELIGIBLE)
        if prompt_signal is not None:
            if summary.assistant_output and self.has_proposed_in_reply(summary.assistant_output):
                self._record_prompted_totals(session_id, prompt_signal.metrics)
                self._refresh_watermark(session_id, prompt_signal.metrics)
                return ModuleTriggerSignal(module_id=self.module_id, should_trigger=False)
            # Defer committing prompted totals until on_check_completed confirms the
            # fallback follow-up actually fired (avoids consuming watermark if gated out).
            self._set_bounded(self._pending_prompted_metrics, session_id, prompt_signal.metrics)
            return ModuleTriggerSignal(
                module_id=self.module_id,
                should_trigger=True,
                reason=str(prompt_signal.reason or "skill_creation_threshold"),
                high_priority=True,
            )
        self._pending_prompted_metrics.pop(session_id, None)
        return ModuleTriggerSignal(module_id=self.module_id, should_trigger=False)

    def on_check_completed(
        self,
        session_id: str,
        *,
        triggered_fallback: bool = False,
    ) -> None:
        pending = self._pending_prompted_metrics.pop(session_id, None)
        if triggered_fallback and pending is not None:
            self._record_prompted_totals(session_id, pending)

    def has_proposed_in_reply(self, assistant_output: str) -> bool:
        if not assistant_output:
            return False
        for sentence in _extract_creation_tail_sentences(assistant_output):
            normalized = sentence.lower()
            if any(cue in normalized for cue in _CREATION_DEFINITIONAL_EXCLUSION_CUES):
                continue
            has_action = any(term in normalized for term in _CREATION_ACTION_TERMS)
            has_skill = any(term in normalized for term in _CREATION_SKILL_TERMS)
            has_cue = any(cue in normalized for cue in _CREATION_INQUIRY_CUES)
            if has_action and has_skill and has_cue:
                return True
        return False

    def on_language_update(self, language: str) -> None:
        self._language = str(language or "cn")

    def on_config_update(self, config: Mapping[str, Any]) -> None:
        if "enabled" in config:
            self._enabled = bool(config["enabled"])
        if "auto_trigger" in config:
            self._auto_trigger = bool(config["auto_trigger"])

    @staticmethod
    def _find_signal(
        signals: list[SkillCreationSignal],
        signal_type: str,
    ) -> SkillCreationSignal | None:
        for signal in signals:
            if signal.signal_type == signal_type:
                return signal
        return None

    def _refresh_watermark(self, session_id: str, metrics: SkillCreationWindowMetrics) -> None:
        self._set_bounded(self._last_followed_tool_call_counts, session_id, metrics.total_raw_tool_calls)

    def _record_prompted_totals(self, session_id: str, metrics: SkillCreationWindowMetrics) -> None:
        self._set_bounded(
            self._last_prompted_tool_totals,
            session_id,
            (
                metrics.total_effective_tool_calling_iterations,
                metrics.total_effective_tool_calls,
            ),
        )


__all__ = ["SKILL_CREATE_MODULE_ID", "SkillCreateModule"]
