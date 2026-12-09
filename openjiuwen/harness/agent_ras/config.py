# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Per-agent Agent RAS configuration (single-Agent)."""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, model_validator

from openjiuwen.core.common.schema.ignored_tool_call import IgnoredToolCallRule
from openjiuwen.harness.agent_ras.models import AnomalyKind, Severity
from openjiuwen.harness.agent_ras.recovery.engine import (
    DEFAULT_SEVERITY_ACTIONS,
    RecoveryAction,
)


class RepeatToolConfig(BaseModel):
    """Thresholds for repeat / loop tool-call detection."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    warning_threshold: int = Field(default=5, ge=2)
    critical_threshold: int = Field(default=10, ge=2)
    global_breaker_threshold: int = Field(default=10, ge=2)
    unknown_tool_threshold: int = Field(default=10, ge=2)
    recoverable_error_threshold: int = Field(
        default=20, ge=2,
        description=(
            "Consecutive LLM turns of recoverable precondition failures "
            "(e.g. read-before-edit / externally-modified file) tolerated "
            "before escalating; hard failures keep using unknown_tool_threshold"
        ),
    )
    hard_failure_total_threshold: int = Field(
        default=20, ge=2,
        description=(
            "Consecutive non-recoverable failures of one tool tolerated when "
            "their error signatures differ. Same-signature failures stop at "
            "unknown_tool_threshold; this backstop stops a model that rotates "
            "between several bad strategies without ever repeating one."
        ),
    )
    ignored_tool_calls: list[IgnoredToolCallRule] = Field(
        default_factory=list,
        description="Outer tool and top-level argument rules excluded from repeat detection",
    )

    @property
    def history_size(self) -> int:
        return max(
            4 * self.critical_threshold,
            2 * self.global_breaker_threshold,
            2 * self.unknown_tool_threshold,
            2 * self.recoverable_error_threshold,
            self.hard_failure_total_threshold,
        )


class LlmThinkingLoopConfig(BaseModel):
    """Thresholds for LLM thinking-loop detection.

    Character-based gates (``len(text)``), not word counts:

    - ``detection_start_chars``: no L1/L2/L3 until cumulative stream length
      reaches this threshold
    - ``text_repetition`` (L1/L2): after start, scan every ``window_max_chars``
      on a near-window of the same size (FIFO trim + scan gate + min length)
    - ``plan_execution`` (L3): after start, semantic skill every
      ``semantic_eval_chars`` incremental chars since last eval
    - Detection / recovery skill names are bound by fault-domain registry
      (``agents.base``), not host-configurable.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    detection_start_chars: int = Field(
        default=30000, ge=1,
        description="Cumulative chars before any L1/L2/L3 detection runs",
    )
    window_max_chars: int = Field(
        default=2000, ge=100,
        description="L1/L2 near-window size, scan interval, and min detect length",
    )
    loop_repeat_threshold: int = Field(default=5, ge=2)
    similar_clause_sim_threshold: float = Field(
        default=0.95,
        ge=0.0,
        le=1.0,
        description=(
            "Kept for config compatibility; L2 similar_clauses now counts "
            "byte-identical canonical clauses and does not use this threshold"
        ),
    )
    semantic_eval_chars: int = Field(
        default=10000, ge=1,
        description="Incremental chars since last L3 eval before next detection",
    )
    semantic_content_enabled: bool = True
    # overthinking 推进豁免（BUG20261116410047）：有推进证据的 overthinking 判定
    # 降级为仅观察（不软停），由下方上限约束最坏情况。
    overthinking_progress_exempt: bool = Field(
        default=True,
        description="Exempt overthinking verdicts that show progress evidence",
    )
    overthinking_progress_exempt_max: int = Field(
        default=3, ge=0,
        description="Max observe-only exemptions per channel per model call; 0 disables",
    )
    overthinking_progress_min_novelty: float = Field(
        default=0.3, ge=0.0, le=1.0,
        description=(
            "Min fraction of clause keys in the eval window that are new vs "
            "all previously evaluated windows for the exemption to apply"
        ),
    )
    overthinking_progress_exempt_max_chars: int = Field(
        default=200000, ge=0,
        description=(
            "Cumulative channel chars beyond which the exemption no longer "
            "applies; 0 = unlimited"
        ),
    )
    # semantic_deadlock 防误判（semantic_deadlock 缺陷，2026-11）：
    # ① 置信度门控——判官置信度不足的死锁判定降级为仅观察（不软停、不恢复）；
    # ② 推进豁免——判官标死锁但程序化证据显示有推进（has_progress + novelty
    #    双门控）时同样豁免，与 overthinking 豁免共享计数与上限约束；
    # ③ 契约完整性兜底（bf337187）——判决缺失必填 has_progress 字段时不完整，
    #    高置信也无法区分「确无推进」与「未观察」，降级为仅观察而非必杀。
    semantic_deadlock_min_confidence: float = Field(
        default=0.8, ge=0.0, le=1.0,
        description=(
            "Min L3 judge confidence for a semantic_deadlock verdict to "
            "trigger recovery; below this the verdict is observe-only. "
            "Verdicts without a parseable confidence value are not gated."
        ),
    )
    semantic_deadlock_missing_progress_observe_only: bool = Field(
        default=True,
        description=(
            "Downgrade semantic_deadlock verdicts whose mandatory has_progress "
            "field is missing to observe-only instead of fail-closed recovery "
            "(incomplete verdicts must not kill healthy sessions)"
        ),
    )
    semantic_deadlock_progress_exempt: bool = Field(
        default=True,
        description=(
            "Exempt semantic_deadlock verdicts that show progress evidence "
            "(shares the overthinking exemption caps/counters)"
        ),
    )
    semantic_eval_max_consecutive_failures: int = Field(
        default=3, ge=0,
        description=(
            "Circuit breaker: consecutive L3 judge invocation failures after "
            "which further semantic evals are disabled for the channel "
            "(L1/L2 local detection remains active); 0 = never break"
        ),
    )


class DetectorsConfig(BaseModel):
    """Toggle + thresholds for every detector."""

    model_config = ConfigDict(extra="forbid")

    repeat_tool: RepeatToolConfig = Field(default_factory=RepeatToolConfig)
    llm_thinking_loop: LlmThinkingLoopConfig = Field(
        default_factory=LlmThinkingLoopConfig,
    )


class RecoveryConfig(BaseModel):
    """Recovery-side knobs (parallel to ``detectors``)."""

    model_config = ConfigDict(extra="forbid")

    # LOW 警告时是否向用户推送可见 notice（steering 始终按 policy 执行）
    notify_user_on_warning: bool = True

    # ⑥: 软停（Termination soft_stop_needs_continue）后允许的恢复续跑次数。
    # AgentRASRail.before_invoke 桥接进 ctx.extra，react_agent 读取生效；
    # 1 与历史硬编码 SOFT_STOP_MAX_CONTINUES 保持一致。
    max_recovery_attempts: int = 1


class RecoveryPolicyConfig(BaseModel):
    """Severity-to-action mapping; optional per-kind overrides."""

    model_config = ConfigDict(extra="forbid")

    severity_actions: dict[Severity, list[RecoveryAction]] = Field(
        default_factory=lambda: dict(DEFAULT_SEVERITY_ACTIONS),
    )
    kind_overrides: dict[AnomalyKind, list[RecoveryAction]] = Field(
        default_factory=dict,
        description="Optional per-AnomalyKind action overrides (empty = use severity only)",
    )


def coerce_message_locale(language: str | None) -> str:
    """Map DeepAgent / prompt language to Agent RAS message locale (cn/en).

    Not a config field — mirrors how SecurityRail / SkillUseRail read
    ``system_prompt_builder.language`` at runtime.
    """
    loc = (language or "cn").strip().lower()
    if loc in ("en", "english"):
        return "en"
    if loc in ("zh", "zh-cn", "zhcn", "chinese", "cn"):
        return "cn"
    return "cn"


class AgentRASConfig(BaseModel):
    """Per-agent Agent RAS framework configuration."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    detectors: DetectorsConfig = Field(default_factory=DetectorsConfig)
    recovery: RecoveryConfig = Field(default_factory=RecoveryConfig)
    policy: RecoveryPolicyConfig = Field(default_factory=RecoveryPolicyConfig)

    @model_validator(mode="after")
    def _validate_thresholds(self) -> "AgentRASConfig":
        repeat = self.detectors.repeat_tool
        if repeat.critical_threshold < repeat.warning_threshold:
            raise ValueError("critical_threshold must be >= warning_threshold")
        return self
