# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Configuration models for standalone Harness self-improvement."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field, replace
from typing import Any

from openjiuwen.rsi.harness_rsi.model_call import DEFAULT_MODEL_CALL_MAX_RETRIES
from openjiuwen.rsi.harness_rsi.feedback import OutputRepairConfig


@dataclass(frozen=True, slots=True)
class DataLoaderConfig:
    """Loading and batching for an existing evaluation dataset."""

    file_pattern: str = "*.json"
    batch_size: int = 1
    batch_balance_keys: list[str] = field(default_factory=lambda: ["dimension", "difficulty", "source", "task_type"])

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DataLoaderConfig":
        return cls(
            file_pattern=str(data.get("file_pattern", "*.json")),
            batch_size=_int_value(data.get("batch_size"), default=1),
            batch_balance_keys=_string_list(
                data.get("batch_balance_keys"),
                default=["dimension", "difficulty", "source", "task_type"],
            ),
        )


@dataclass(frozen=True, slots=True)
class ModelConfigs:
    """Model references used by the three runtime stages."""

    evaluation: str = ""
    analysis: str = ""
    member_optimization: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ModelConfigs":
        return cls(
            evaluation=str(data.get("evaluation", "")),
            analysis=str(data.get("analysis", "")),
            member_optimization=str(data.get("member_optimization", "")),
        )


SINGLE_HARNESS_BACKEND = "single_harness"
HARNESS_PROVIDER_BACKEND = "harness_provider"


@dataclass(frozen=True, slots=True)
class HarnessProviderTargetConfig:
    """Third-party harness provider answering cases for the ``harness_provider`` backend.

    The agent template supplies the persona prompt the provider already receives
    in a chat; the candidate Plugin's prompt sections are appended after it.
    ``metadata`` is copied verbatim into every case's ``HarnessContext.metadata``.
    """

    provider_name: str = ""
    agent_template_path: str = ""
    provider_config: dict[str, Any] = field(default_factory=dict)
    language: str = "cn"
    metadata: dict[str, Any] = field(default_factory=dict)
    turn_timeout_sec: int = 900

    def __post_init__(self) -> None:
        if not isinstance(self.provider_config, dict):
            raise ValueError("evaluator.harness_provider.provider_config must be a mapping")
        if not isinstance(self.metadata, dict):
            raise ValueError("evaluator.harness_provider.metadata must be a mapping")
        if "rsi" in self.metadata:
            raise ValueError("evaluator.harness_provider.metadata key 'rsi' is reserved")
        if type(self.turn_timeout_sec) is not int or self.turn_timeout_sec < 1:
            raise ValueError("evaluator.harness_provider.turn_timeout_sec must be a positive integer")

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "HarnessProviderTargetConfig":
        return cls(
            provider_name=str(data.get("provider_name", "") or "").strip(),
            agent_template_path=str(data.get("agent_template_path", "") or "").strip(),
            provider_config=_mapping_value(data.get("provider_config"), "provider_config"),
            language=str(data.get("language", "cn") or "cn"),
            metadata=_mapping_value(data.get("metadata"), "metadata"),
            turn_timeout_sec=_int_value(data.get("turn_timeout_sec"), default=900),
        )


@dataclass(frozen=True, slots=True)
class EvaluatorConfig:
    """Standalone Harness execution and explicitly selected scoring."""

    model_config_ref: str = ""
    backend: str = SINGLE_HARNESS_BACKEND
    evaluation_method: str = "script-based"
    judge_model_config_ref: str = ""
    judge_agent_max_iterations: int = 300
    judge_timeout_sec: int = 900
    judge_max_retries: int = 2
    output_repair: OutputRepairConfig = field(default_factory=OutputRepairConfig)
    judge_success_score: float = 0.8
    score_mode: str = "binary"
    judge_baseline_comparison: bool = True
    transient_case_retry_limit: int = 2
    solver_backend: str = "deep_agent"
    solver_max_iterations: int = 300
    jiuwenswarm_executable: str = ""
    jiuwenswarm_python: str = ""
    jiuwenswarm_expected_version: str = ""
    jiuwenswarm_startup_timeout_sec: int = 120
    jiuwenswarm_runtime_timeout_sec: int = 3600
    jiuwenswarm_runtime_profile: str = "task86"
    solver_on_max_iterations: str = "error"
    solver_max_iterations_hard_limit: int = 300
    harness_provider: HarnessProviderTargetConfig = field(default_factory=HarnessProviderTargetConfig)

    def __post_init__(self) -> None:
        if self.backend == HARNESS_PROVIDER_BACKEND:
            target = self.harness_provider
            if not target.provider_name or not target.agent_template_path:
                raise ValueError(
                    "evaluator.harness_provider requires provider_name and agent_template_path"
                    " when evaluator.backend is harness_provider"
                )
        if self.score_mode not in {"binary", "continuous"}:
            raise ValueError("evaluator.score_mode must be binary or continuous")
        if not isinstance(self.judge_baseline_comparison, bool):
            raise ValueError("evaluator.judge_baseline_comparison must be a boolean")
        if type(self.solver_max_iterations) is not int or self.solver_max_iterations < 1:
            raise ValueError("evaluator.solver_max_iterations must be a positive integer")
        hard_limit = self.solver_max_iterations_hard_limit
        if type(hard_limit) is not int or hard_limit < self.solver_max_iterations:
            raise ValueError("evaluator.solver_max_iterations_hard_limit must be an integer >= solver_max_iterations")
        if self.solver_on_max_iterations not in ("error", "return_observations"):
            raise ValueError("evaluator.solver_on_max_iterations is invalid")

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "EvaluatorConfig":
        return cls(
            model_config_ref=str(data.get("model_config_ref", "")),
            backend=str(data.get("backend", SINGLE_HARNESS_BACKEND)),
            evaluation_method=str(data.get("evaluation_method", "script-based")),
            judge_model_config_ref=str(data.get("judge_model_config_ref", "")),
            judge_agent_max_iterations=_int_value(
                data.get("judge_agent_max_iterations"), default=cls().judge_agent_max_iterations,
            ),
            judge_timeout_sec=_int_value(data.get("judge_timeout_sec"), default=900),
            judge_max_retries=_int_value(data.get("judge_max_retries"), default=2),
            output_repair=OutputRepairConfig.from_dict(data.get("output_repair")),
            judge_success_score=float(data.get("judge_success_score", 0.8)),
            score_mode=str(data.get("score_mode", "binary")),
            judge_baseline_comparison=_bool_value(data.get("judge_baseline_comparison"), default=True),
            transient_case_retry_limit=_int_value(
                data.get("transient_case_retry_limit"),
                default=2,
            ),
            solver_backend=str(data.get("solver_backend", "deep_agent")),
            solver_max_iterations=_solver_iteration_limit(data.get("solver_max_iterations")),
            solver_on_max_iterations=str(data.get("solver_on_max_iterations", "error")),
            solver_max_iterations_hard_limit=_solver_iteration_limit(
                data.get(
                    "solver_max_iterations_hard_limit",
                    max(300, _solver_iteration_limit(data.get("solver_max_iterations"))),
                ),
            ),
            jiuwenswarm_executable=str(data.get("jiuwenswarm_executable", "")),
            jiuwenswarm_python=str(data.get("jiuwenswarm_python", "")),
            jiuwenswarm_expected_version=str(data.get("jiuwenswarm_expected_version", "")),
            jiuwenswarm_startup_timeout_sec=_int_value(
                data.get("jiuwenswarm_startup_timeout_sec"),
                default=120,
            ),
            jiuwenswarm_runtime_timeout_sec=_int_value(
                data.get("jiuwenswarm_runtime_timeout_sec"),
                default=3600,
            ),
            jiuwenswarm_runtime_profile=str(data.get("jiuwenswarm_runtime_profile", "task86")),
            harness_provider=HarnessProviderTargetConfig.from_dict(
                _mapping_value(data.get("harness_provider"), "harness_provider")
            ),
        )


def evaluator_protocol_config(config: EvaluatorConfig) -> dict[str, Any]:
    """Keep historical evaluator fingerprints stable for legacy binary runs."""
    payload = asdict(config)
    if config.backend != HARNESS_PROVIDER_BACKEND:
        # Fingerprints written before the provider backend existed have no such key.
        payload.pop("harness_provider")
    if config.score_mode == "binary":
        payload.pop("score_mode")
    if config.score_mode == "binary" or not config.judge_baseline_comparison:
        payload.pop("judge_baseline_comparison")
    return payload


@dataclass(frozen=True, slots=True)
class EvaluationResultAnalyzerConfig:
    """Post-evaluation causal diagnosis."""

    model_config_ref: str = ""
    diagnosis_agent_model_config_ref: str = ""
    diagnosis_agent_max_retries: int = DEFAULT_MODEL_CALL_MAX_RETRIES
    diagnosis_agent_max_concurrency: int = 5
    diagnosis_agent_max_iterations: int = 300
    causal_investigation_required: bool = True
    max_issues: int = 20
    evidence_limit_per_issue: int = 5
    output_filename: str = "issues.yaml"
    output_repair: OutputRepairConfig = field(default_factory=OutputRepairConfig)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "EvaluationResultAnalyzerConfig":
        return cls(
            model_config_ref=str(data.get("model_config_ref", "")),
            diagnosis_agent_model_config_ref=str(data.get("diagnosis_agent_model_config_ref", "")),
            diagnosis_agent_max_retries=_int_value(
                data.get("diagnosis_agent_max_retries"),
                default=DEFAULT_MODEL_CALL_MAX_RETRIES,
            ),
            diagnosis_agent_max_concurrency=_int_value(
                data.get("diagnosis_agent_max_concurrency"),
                default=5,
            ),
            diagnosis_agent_max_iterations=_int_value(
                data.get("diagnosis_agent_max_iterations"),
                default=cls().diagnosis_agent_max_iterations,
            ),
            causal_investigation_required=_bool_value(
                data.get("causal_investigation_required"),
                default=True,
            ),
            max_issues=_int_value(data.get("max_issues"), default=20),
            evidence_limit_per_issue=_int_value(data.get("evidence_limit_per_issue"), default=5),
            output_filename=str(data.get("output_filename", "issues.yaml")),
            output_repair=OutputRepairConfig.from_dict(data.get("output_repair")),
        )


@dataclass(frozen=True, slots=True)
class MemberOptimizerConfig:
    """Candidate generation and verification for one Expert Harness."""

    model_config_ref: str = ""
    action_group_configs: list[str] = field(default_factory=list)
    agent_skills_dirs: list[str] = field(default_factory=list)
    freeze: bool = False
    max_roles_per_run: int = 2
    min_attribution_confidence: float = 0.5
    attribution_retry_limit: int = DEFAULT_MODEL_CALL_MAX_RETRIES
    stage_retry_limit: int = DEFAULT_MODEL_CALL_MAX_RETRIES
    action_planning_max_attempts: int = 10
    max_cases_per_issue: int = 3
    max_trace_excerpt_chars: int = 4000
    max_result_excerpt_chars: int = 2000
    allow_empty_harness_refs_noop: bool = True
    execution_concurrency: int = 2
    role_execution_concurrency: int = 2
    action_execution_concurrency_per_role: int = 2
    allowed_action_groups: list[str] = field(default_factory=list)
    allowed_prompt_surfaces: list[str] = field(default_factory=list)
    max_actions_per_plan: int = 0
    max_issue_attempts_per_batch: int = 0
    max_repair_rounds_per_batch: int = 3
    sibling_candidate_count: int = 1
    improver_policy_ref: str = ""
    candidate_min_score_delta: float = 0.0
    candidate_min_target_behavior_delta: float = 0.0
    candidate_non_target_max_regression: float = 0.0
    candidate_holdout_cases: int = 0
    candidate_holdout_max_regression: float = 0.0
    adapt_frozen_team_issues: bool = False
    output_repair: OutputRepairConfig = field(default_factory=OutputRepairConfig)

    runtime_iteration_hard_limit: int = 300

    def __post_init__(self) -> None:
        if type(self.action_planning_max_attempts) is not int or self.action_planning_max_attempts < 1:
            raise ValueError("member_optimizer.action_planning_max_attempts must be a positive integer")

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MemberOptimizerConfig":
        return cls(
            model_config_ref=str(data.get("model_config_ref", "")),
            runtime_iteration_hard_limit=_solver_iteration_limit(data.get("runtime_iteration_hard_limit", 300)),
            action_group_configs=_string_list(data.get("action_group_configs")),
            agent_skills_dirs=_string_list(data.get("agent_skills_dirs")),
            freeze=_bool_value(data.get("freeze"), default=False),
            max_roles_per_run=_int_value(data.get("max_roles_per_run"), default=2),
            min_attribution_confidence=_float_value(data.get("min_attribution_confidence"), default=0.5),
            attribution_retry_limit=_int_value(
                data.get("attribution_retry_limit"),
                default=DEFAULT_MODEL_CALL_MAX_RETRIES,
            ),
            stage_retry_limit=_int_value(
                data.get("stage_retry_limit"),
                default=DEFAULT_MODEL_CALL_MAX_RETRIES,
            ),
            action_planning_max_attempts=data.get("action_planning_max_attempts", 10),
            max_cases_per_issue=_int_value(data.get("max_cases_per_issue"), default=3),
            max_trace_excerpt_chars=_int_value(data.get("max_trace_excerpt_chars"), default=4000),
            max_result_excerpt_chars=_int_value(data.get("max_result_excerpt_chars"), default=2000),
            allow_empty_harness_refs_noop=_bool_value(
                data.get("allow_empty_harness_refs_noop"),
                default=True,
            ),
            execution_concurrency=_int_value(data.get("execution_concurrency"), default=2),
            role_execution_concurrency=_int_value(data.get("role_execution_concurrency"), default=2),
            action_execution_concurrency_per_role=_int_value(
                data.get("action_execution_concurrency_per_role"),
                default=2,
            ),
            allowed_action_groups=_string_list(data.get("allowed_action_groups")),
            allowed_prompt_surfaces=_string_list(data.get("allowed_prompt_surfaces")),
            max_actions_per_plan=_int_value(data.get("max_actions_per_plan"), default=0),
            max_issue_attempts_per_batch=_int_value(
                data.get("max_issue_attempts_per_batch"),
                default=0,
            ),
            max_repair_rounds_per_batch=_int_value(
                data.get("max_repair_rounds_per_batch"),
                default=3,
            ),
            sibling_candidate_count=_int_value(
                data.get("sibling_candidate_count"),
                default=1,
            ),
            improver_policy_ref=str(data.get("improver_policy_ref", "")),
            candidate_min_score_delta=_float_value(data.get("candidate_min_score_delta"), default=0.0),
            candidate_min_target_behavior_delta=_float_value(
                data.get("candidate_min_target_behavior_delta"),
                default=0.0,
            ),
            candidate_non_target_max_regression=_float_value(
                data.get("candidate_non_target_max_regression"),
                default=0.0,
            ),
            candidate_holdout_cases=_int_value(data.get("candidate_holdout_cases"), default=0),
            candidate_holdout_max_regression=_float_value(
                data.get("candidate_holdout_max_regression"),
                default=0.0,
            ),
            adapt_frozen_team_issues=_bool_value(data.get("adapt_frozen_team_issues"), default=False),
            output_repair=OutputRepairConfig.from_dict(data.get("output_repair")),
        )


@dataclass(frozen=True, slots=True)
class OrchestratorSchedulingConfig:
    """Selection policy for the iterative single-Harness loop."""

    evaluation_strategy: str = "hybrid"
    coordination_strategy: str = "team_first_single_pass"
    full_evaluation_enabled: bool = True
    full_evaluation_concurrency: int = 2

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "OrchestratorSchedulingConfig":
        if "promotion_policy" in data:
            raise ValueError("scheduling.promotion_policy must be migrated to promotion.policy_version")
        config = cls(
            evaluation_strategy=str(data.get("evaluation_strategy", "hybrid")),
            coordination_strategy=str(data.get("coordination_strategy", "team_first_single_pass")),
            full_evaluation_enabled=_bool_value(data.get("full_evaluation_enabled"), default=True),
            full_evaluation_concurrency=_int_value(data.get("full_evaluation_concurrency"), default=2),
        )
        config.validate()
        return config

    def validate(self) -> None:
        if (isinstance(self.full_evaluation_concurrency, bool)
                or not isinstance(self.full_evaluation_concurrency, int)
                or self.full_evaluation_concurrency < 1):
            raise ValueError("scheduling.full_evaluation_concurrency must be a positive integer")
        if self.evaluation_strategy != "hybrid":
            raise ValueError("scheduling.evaluation_strategy must be hybrid")
        if self.coordination_strategy != "team_first_single_pass":
            raise ValueError("scheduling.coordination_strategy must be team_first_single_pass")


def _require_unit_interval(value: float, name: str) -> None:
    numeric = not isinstance(value, bool) and isinstance(value, (int, float))
    finite = numeric and math.isfinite(value)
    if not finite or not 0 <= value <= 1:
        raise ValueError(f"{name} must be a finite number between 0 and 1")


@dataclass(frozen=True, slots=True)
class PromotionConfig:
    """Versioned score authority; historical tasks retain their original policy."""

    policy_version: str = "continuous_two_stage_v2"
    min_improvement: float = 0.05
    non_target_max_regression: float = 0.05

    def __post_init__(self) -> None:
        if self.policy_version not in {"legacy_epoch_v1", "continuous_two_stage_v2"}:
            raise ValueError("unsupported promotion.policy_version; start a new task using continuous_two_stage_v2")
        _require_unit_interval(self.min_improvement, "promotion.min_improvement")
        _require_unit_interval(self.non_target_max_regression, "promotion.non_target_max_regression")

    @property
    def continuous(self) -> bool:
        """Whether the run uses full-package continuous promotion."""
        return self.policy_version == "continuous_two_stage_v2"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PromotionConfig":
        if (
            data.get("policy_version", cls().policy_version) == "continuous_two_stage_v2"
            and "confirmation_runs" in data
        ):
            raise ValueError("continuous_two_stage_v2 has only target and full evaluations; remove confirmation_runs")
        return cls(
            policy_version=str(data.get("policy_version", cls().policy_version)),
            min_improvement=_float_value(data.get("min_improvement"), default=0.05),
            non_target_max_regression=_float_value(data.get("non_target_max_regression"), default=0.05),
        )


@dataclass(frozen=True, slots=True)
class AutoCoordinatingHarnessConfig:
    """Top-level standalone Harness optimization configuration."""

    workspace_dir: str = ""
    max_epochs: int = 5
    model_configs: ModelConfigs = field(default_factory=ModelConfigs)
    data_loader: DataLoaderConfig = field(default_factory=DataLoaderConfig)
    evaluator: EvaluatorConfig = field(default_factory=EvaluatorConfig)
    evaluation_result_analyzer: EvaluationResultAnalyzerConfig = field(default_factory=EvaluationResultAnalyzerConfig)
    member_optimizer: MemberOptimizerConfig = field(default_factory=MemberOptimizerConfig)
    scheduling: OrchestratorSchedulingConfig = field(default_factory=OrchestratorSchedulingConfig)
    promotion: PromotionConfig = field(default_factory=PromotionConfig)

    def __post_init__(self) -> None:
        if self.promotion.continuous and self.evaluator.score_mode != "continuous":
            object.__setattr__(self, "evaluator", replace(self.evaluator, score_mode="continuous"))

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AutoCoordinatingHarnessConfig":
        model_configs = ModelConfigs.from_dict(_mapping(data.get("model_configs")))
        evaluator = EvaluatorConfig.from_dict(_mapping(data.get("evaluator")))
        analyzer = EvaluationResultAnalyzerConfig.from_dict(_mapping(data.get("evaluation_result_analyzer")))
        member_data = _mapping(data.get("member_optimizer"))
        optimizer = MemberOptimizerConfig.from_dict(member_data)
        scheduling_data = dict(_mapping(data.get("scheduling")))
        promotion_data = dict(_mapping(data.get("promotion")))
        if "promotion_policy" in scheduling_data:
            legacy_policy = scheduling_data.pop("promotion_policy")
            if legacy_policy != "epoch_full_evaluation":
                raise ValueError("unsupported scheduling.promotion_policy; use promotion.policy_version")
            if promotion_data.get("policy_version", "legacy_epoch_v1") != "legacy_epoch_v1":
                raise ValueError(
                    "conflicting scheduling.promotion_policy and promotion.policy_version; remove the old selector"
                )
            promotion_data["policy_version"] = "legacy_epoch_v1"
        promotion = PromotionConfig.from_dict(promotion_data)
        model_configs = ModelConfigs(
            evaluation=model_configs.evaluation or evaluator.model_config_ref,
            analysis=model_configs.analysis or analyzer.model_config_ref,
            member_optimization=model_configs.member_optimization or optimizer.model_config_ref,
        )
        config = cls(
            workspace_dir=str(data.get("workspace_dir", "")),
            max_epochs=_int_value(data.get("max_epochs"), default=5),
            model_configs=model_configs,
            data_loader=DataLoaderConfig.from_dict(_mapping(data.get("data_loader"))),
            evaluator=replace(evaluator, model_config_ref=model_configs.evaluation),
            evaluation_result_analyzer=replace(analyzer, model_config_ref=model_configs.analysis),
            member_optimizer=replace(
                optimizer, model_config_ref=model_configs.member_optimization,
                runtime_iteration_hard_limit=(
                    optimizer.runtime_iteration_hard_limit
                    if "runtime_iteration_hard_limit" in member_data
                    else evaluator.solver_max_iterations_hard_limit
                ),
            ),
            scheduling=OrchestratorSchedulingConfig.from_dict(scheduling_data),
            promotion=promotion,
        )
        config.validate()
        return config

    def validate(self) -> None:
        if self.max_epochs < 1:
            raise ValueError("max_epochs must be greater than or equal to 1")
        self.scheduling.validate()
        if self.data_loader.batch_size < 1:
            raise ValueError("data_loader.batch_size must be greater than or equal to 1")
        if not self.data_loader.batch_balance_keys:
            raise ValueError("data_loader.batch_balance_keys must not be empty")
        if self.evaluation_result_analyzer.max_issues < 1:
            raise ValueError("evaluation_result_analyzer.max_issues must be greater than or equal to 1")
        if self.evaluation_result_analyzer.evidence_limit_per_issue < 1:
            raise ValueError("evaluation_result_analyzer.evidence_limit_per_issue must be greater than or equal to 1")
        if self.evaluator.solver_backend not in {"deep_agent", "jiuwenswarm"}:
            raise ValueError("evaluator.solver_backend must be one of: deep_agent, jiuwenswarm")
        if self.evaluator.jiuwenswarm_startup_timeout_sec < 1:
            raise ValueError("evaluator.jiuwenswarm_startup_timeout_sec must be greater than or equal to 1")
        if self.evaluator.jiuwenswarm_runtime_timeout_sec < 1:
            raise ValueError("evaluator.jiuwenswarm_runtime_timeout_sec must be greater than or equal to 1")
        if self.member_optimizer.max_issue_attempts_per_batch < 0:
            raise ValueError("member_optimizer.max_issue_attempts_per_batch must be greater than or equal to 0")
        if self.member_optimizer.max_repair_rounds_per_batch < 1:
            raise ValueError("member_optimizer.max_repair_rounds_per_batch must be greater than or equal to 1")
        if self.member_optimizer.sibling_candidate_count < 1:
            raise ValueError("member_optimizer.sibling_candidate_count must be greater than or equal to 1")


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _mapping_value(value: Any, name: str) -> dict[str, Any]:
    """Return a copy of an optional mapping, rejecting any other type."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"evaluator.{name} must be a mapping")
    return dict(value)


def _string_list(value: Any, *, default: list[str] | None = None) -> list[str]:
    if value is None:
        return list(default or [])
    if isinstance(value, str):
        return [value]
    if isinstance(value, list | tuple):
        return [str(item) for item in value if item is not None]
    raise ValueError(f"expected a list of strings, got {type(value).__name__}")


def _bool_value(value: Any, *, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in {0, 1}:
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "yes", "y", "1", "on"}:
            return True
        if normalized in {"false", "no", "n", "0", "off"}:
            return False
    raise ValueError(f"expected a boolean value, got {value!r}")


def _int_value(value: Any, *, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError(f"expected an integer value, got {value!r}")
    return int(value)


def _solver_iteration_limit(value: Any) -> int:
    if value is None:
        return 300
    if isinstance(value, str):
        try:
            value = int(value)
        except ValueError as exc:
            raise ValueError("evaluator.solver_max_iterations must be a positive integer") from exc
    if type(value) is not int or value < 1:
        raise ValueError("evaluator.solver_max_iterations must be a positive integer")
    return value


def _float_value(value: Any, *, default: float) -> float:
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError(f"expected a numeric value, got {value!r}")
    return float(value)


__all__ = [
    "AutoCoordinatingHarnessConfig",
    "DataLoaderConfig",
    "EvaluationResultAnalyzerConfig",
    "EvaluatorConfig",
    "HARNESS_PROVIDER_BACKEND",
    "HarnessProviderTargetConfig",
    "MemberOptimizerConfig",
    "ModelConfigs",
    "OrchestratorSchedulingConfig",
    "PromotionConfig",
    "SINGLE_HARNESS_BACKEND",
]
