# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Evolution rail implementations and their historical harness exports."""

from importlib import import_module
from typing import TYPE_CHECKING

from openjiuwen.harness.rails.evolution.approval_events import (
    attach_evolution_meta,
    build_evolution_progress_event,
    build_skill_approval_event,
)
from openjiuwen.harness.rails.evolution.approval_runtime import EvolutionApprovalRuntime
from openjiuwen.harness.rails.evolution.commands import (
    build_evolve_review_command_prompt,
    build_rebuild_command_prompt,
    build_simplify_command_prompt,
)
from openjiuwen.harness.rails.evolution.configuration import (
    configure_skill_evolution,
    configure_skill_evolution_runtime,
    configure_ttse_evolution,
    configure_ttse_evolution_runtime,
    configure_unified_evolution,
    configure_unified_evolution_runtime,
    unconfigure_skill_evolution,
    unconfigure_ttse_evolution,
    unconfigure_unified_evolution,
)
from openjiuwen.harness.rails.evolution.context_evolution_rail import ContextEvolutionRail
from openjiuwen.harness.rails.evolution.context_evolve_rail import ContextEvolveRail
from openjiuwen.harness.rails.evolution.contracts import (
    EvolutionHostEventMeta,
    EvolutionRequestResult,
    SimplifyRequestResult,
)
from openjiuwen.harness.rails.evolution.evolution_interrupt_rail import (
    EvolutionInterruptRail,
    EvolutionInterruptSpec,
)
from openjiuwen.harness.rails.evolution.manager import (
    DispatchReceipt,
    EvolutionManager,
    EvolutionModule,
    EvolutionPromptBuilder,
    EvolutionRegistry,
    ExplicitTriggerRequest,
    ExplicitTriggerResult,
    FOLLOW_UP_ROUND_BOUNDARY_EVENT,
    FOLLOW_UP_SOURCE_EVOLUTION_SELF_CHECK,
    FixedIntervalTriggerGate,
    FrozenTrajectorySnapshot,
    GateDecision,
    HistoryAttachmentContribution,
    InteractionMode,
    MaintenanceContext,
    ModuleBindingContext,
    ModuleRoutingProfile,
    ModuleTriggerSignal,
    NO_USER_OUTPUT_SENTINEL,
    PromptContribution,
    SKILL_CREATE_MODULE_ID,
    SKILL_EVOLUTION_MODULE_ID,
    SharedTrajectoryHub,
    SignalUnionTriggerGate,
    SilentTaskRunner,
    SkillCreateModule,
    SkillEvolutionModule,
    ToolRegistration,
    TrajectoryViewKind,
    TriggerGateStrategy,
    TurnSignalSummary,
    UNIFIED_EVOLUTION_FOLLOW_UP_TAG,
    UnifiedEvolutionRail,
    UnifiedTriggerGate,
)
from openjiuwen.harness.rails.evolution.evolution_rail import (
    EvolutionRail,
    EvolutionTriggerPoint,
    PreparedEvolutionInput,
)
from openjiuwen.harness.rails.evolution.member_skill_evolution_rail import (
    MemberSkillEvolutionRail,
)
from openjiuwen.harness.rails.evolution.metis_context_evolve_rail import MetisContextEvolveRail
from openjiuwen.harness.rails.evolution.review.runtime import EvolutionReviewRuntime
from openjiuwen.harness.rails.evolution.review.subagent import (
    EVOLUTION_REVIEW_AGENT_NAME,
    build_evolution_review_agent_config,
    ensure_evolution_review_agent_config,
    remove_evolution_review_agent_config,
)
from openjiuwen.harness.rails.evolution.skill_evolution_rail import SkillEvolutionRail
from openjiuwen.harness.rails.evolution.skill_evolution_sharing import SkillEvolutionSharingMixin
from openjiuwen.harness.rails.evolution.symphony_edge_evaluator import (
    SymphonyEdgeEndpointSummary,
    SymphonyEdgeEvaluationSummary,
    evaluate_symphony_edge_candidates,
)
from openjiuwen.harness.rails.evolution.symphony_edge_evidence import (
    SymphonyEdgeCandidate,
    SymphonyEdgeDecision,
    build_model_edge_decisions,
    build_symphony_edge_candidates,
)
from openjiuwen.harness.rails.evolution.symphony_execution_fragments import (
    SymphonyExecutionFragment,
    project_symphony_execution_fragments,
)
from openjiuwen.harness.rails.evolution.symphony_execution_graph import (
    CapabilityIdentity,
    CapabilitySnapshotProvider,
    build_symphony_execution_graph,
)
from openjiuwen.harness.rails.evolution.symphony_graph_evolution_rail import (
    GraphSnapshotProvider,
    PublishedCapabilitySnapshotProvider,
    SymphonyEvolutionSubmitCallback,
    SymphonyGraphEvolutionInput,
    SymphonyGraphEvolutionRail,
    TeamSymphonyGraphEvolutionRail,
)
from openjiuwen.harness.rails.evolution.team_context_evolution_rail import (
    MergedMemoryItem,
    MergedRetrieveResult,
    TeamContextEvolutionRail,
    TeamInsightBuffer,
    TeamInsightEntry,
)
from openjiuwen.harness.rails.evolution.team_member_skill_evolution_rail import TeamMemberSkillEvolutionRail
from openjiuwen.harness.rails.evolution.team_skill_evolution_rail import TeamSkillEvolutionRail
from openjiuwen.harness.rails.evolution.trajectory_rail import TrajectoryRail
from openjiuwen.harness.rails.skills.skill_create_rail import SkillCreateRail
from openjiuwen.harness.rails.skills.team_skill_create_rail import TeamSkillCreateRail

if TYPE_CHECKING:
    from openjiuwen.harness.rails.evolution.context_evolution_rail import SummarizeTrajectoriesInput
    from openjiuwen.harness.rails.evolution.manager.modules.ttse import (
        TTSE_COMMIT_TOOL_NAME,
        TTSE_MODULE_ID,
        TTSEEvolutionModule,
    )

__all__ = [
    "PublishedCapabilitySnapshotProvider",
    "EVOLUTION_REVIEW_AGENT_NAME",
    "EvolutionApprovalRuntime",
    "EvolutionHostEventMeta",
    "EvolutionInterruptRail",
    "EvolutionInterruptSpec",
    "DispatchReceipt",
    "EvolutionManager",
    "EvolutionModule",
    "EvolutionPromptBuilder",
    "EvolutionRegistry",
    "ExplicitTriggerRequest",
    "ExplicitTriggerResult",
    "FixedIntervalTriggerGate",
    "FrozenTrajectorySnapshot",
    "GateDecision",
    "HistoryAttachmentContribution",
    "InteractionMode",
    "MaintenanceContext",
    "ModuleBindingContext",
    "ModuleRoutingProfile",
    "ModuleTriggerSignal",
    "NO_USER_OUTPUT_SENTINEL",
    "PromptContribution",
    "SKILL_CREATE_MODULE_ID",
    "SKILL_EVOLUTION_MODULE_ID",
    "TTSE_COMMIT_TOOL_NAME",
    "TTSE_MODULE_ID",
    "SharedTrajectoryHub",
    "SignalUnionTriggerGate",
    "SilentTaskRunner",
    "SkillCreateModule",
    "SkillEvolutionModule",
    "TTSEEvolutionModule",
    "ToolRegistration",
    "TrajectoryViewKind",
    "TriggerGateStrategy",
    "TurnSignalSummary",
    "UNIFIED_EVOLUTION_FOLLOW_UP_TAG",
    "FOLLOW_UP_ROUND_BOUNDARY_EVENT",
    "FOLLOW_UP_SOURCE_EVOLUTION_SELF_CHECK",
    "UnifiedEvolutionRail",
    "UnifiedTriggerGate",
    "configure_unified_evolution",
    "configure_unified_evolution_runtime",
    "unconfigure_unified_evolution",
    "EvolutionRail",
    "EvolutionRequestResult",
    "EvolutionReviewRuntime",
    "EvolutionTriggerPoint",
    "PreparedEvolutionInput",
    "SimplifyRequestResult",
    "SkillCreateRail",
    "SkillEvolutionRail",
    "MemberSkillEvolutionRail",
    "SkillEvolutionSharingMixin",
    "CapabilityIdentity",
    "CapabilitySnapshotProvider",
    "GraphSnapshotProvider",
    "SymphonyEdgeCandidate",
    "SymphonyEdgeDecision",
    "SymphonyEdgeEndpointSummary",
    "SymphonyEdgeEvaluationSummary",
    "SymphonyExecutionFragment",
    "SymphonyEvolutionSubmitCallback",
    "SymphonyGraphEvolutionInput",
    "SymphonyGraphEvolutionRail",
    "TeamSymphonyGraphEvolutionRail",
    "TeamSkillCreateRail",
    "TeamMemberSkillEvolutionRail",
    "TeamSkillEvolutionRail",
    "TrajectoryRail",
    "attach_evolution_meta",
    "build_evolution_progress_event",
    "build_evolve_review_command_prompt",
    "ContextEvolutionRail",
    "ContextEvolveRail",
    "MergedMemoryItem",
    "MergedRetrieveResult",
    "SummarizeTrajectoriesInput",
    "MetisContextEvolveRail",
    "TeamContextEvolutionRail",
    "TeamInsightBuffer",
    "TeamInsightEntry",
    "build_rebuild_command_prompt",
    "build_simplify_command_prompt",
    "build_skill_approval_event",
    "build_model_edge_decisions",
    "build_symphony_edge_candidates",
    "build_symphony_execution_graph",
    "evaluate_symphony_edge_candidates",
    "project_symphony_execution_fragments",
    "build_evolution_review_agent_config",
    "configure_skill_evolution",
    "configure_skill_evolution_runtime",
    "ensure_evolution_review_agent_config",
    "remove_evolution_review_agent_config",
    "unconfigure_skill_evolution",
    "configure_ttse_evolution",
    "configure_ttse_evolution_runtime",
    "unconfigure_ttse_evolution",
    "TTSEConfig",
    "TTSERail",
    "TTSERecordStore",
    "SuccessDetector",
    "SuccessOutcome",
    "TrajectoryErrorSuccessDetector",
    "SignalBasedSuccessDetector",
]

_LAZY_ATTRS = {
    "SummarizeTrajectoriesInput": (
        "openjiuwen.harness.rails.evolution.context_evolution_rail", "SummarizeTrajectoriesInput"
    ),
    "TTSERail": ("openjiuwen.harness.rails.evolution.ttse_rail", "TTSERail"),
    "TTSEEvolutionModule": (
        "openjiuwen.harness.rails.evolution.manager.modules.ttse",
        "TTSEEvolutionModule",
    ),
    "TTSE_MODULE_ID": (
        "openjiuwen.harness.rails.evolution.manager.modules.ttse",
        "TTSE_MODULE_ID",
    ),
    "TTSE_COMMIT_TOOL_NAME": (
        "openjiuwen.harness.rails.evolution.manager.modules.ttse",
        "TTSE_COMMIT_TOOL_NAME",
    ),
    "TTSEConfig": ("openjiuwen.agent_evolving.ttse", "TTSEConfig"),
    "TTSERecordStore": ("openjiuwen.agent_evolving.ttse", "TTSERecordStore"),
    "SuccessDetector": ("openjiuwen.agent_evolving.ttse", "SuccessDetector"),
    "SuccessOutcome": ("openjiuwen.agent_evolving.ttse", "SuccessOutcome"),
    "TrajectoryErrorSuccessDetector": ("openjiuwen.agent_evolving.ttse", "TrajectoryErrorSuccessDetector"),
    "SignalBasedSuccessDetector": ("openjiuwen.agent_evolving.ttse", "SignalBasedSuccessDetector"),
}


def __getattr__(name: str):
    """Load optional evolution exports on demand."""
    target = _LAZY_ATTRS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(import_module(module_name), attr_name)
    globals()[name] = value
    return value


def __dir__():
    return sorted({*globals().keys(), *_LAZY_ATTRS})
