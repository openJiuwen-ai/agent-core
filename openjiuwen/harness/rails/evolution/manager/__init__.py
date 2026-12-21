# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unified online evolution manager package."""

from openjiuwen.harness.rails.evolution.manager.manager import EvolutionManager
from openjiuwen.harness.rails.evolution.manager.module import EvolutionModule
from openjiuwen.harness.rails.evolution.manager.modules import (
    SKILL_CREATE_MODULE_ID,
    SKILL_EVOLUTION_MODULE_ID,
    TTSE_COMMIT_TOOL_NAME,
    TTSE_MODULE_ID,
    SkillCreateModule,
    SkillEvolutionModule,
    TTSEEvolutionModule,
)
from openjiuwen.harness.rails.evolution.manager.prompt_builder import (
    EvolutionPromptBuilder,
    NO_USER_OUTPUT_SENTINEL,
    UNIFIED_EVOLUTION_FOLLOW_UP_TAG,
)
from openjiuwen.harness.rails.evolution.manager.registry import EvolutionRegistry
from openjiuwen.harness.rails.evolution.manager.runner import SilentTaskRunner
from openjiuwen.harness.rails.evolution.manager.trajectory_hub import SharedTrajectoryHub
from openjiuwen.harness.rails.evolution.manager.trigger_gate import (
    FixedIntervalTriggerGate,
    SignalUnionTriggerGate,
    TriggerGateStrategy,
    UnifiedTriggerGate,
)
from openjiuwen.harness.rails.evolution.manager.types import (
    DispatchReceipt,
    ExplicitTriggerRequest,
    ExplicitTriggerResult,
    FrozenTrajectorySnapshot,
    GateDecision,
    HistoryAttachmentContribution,
    InteractionMode,
    MaintenanceContext,
    ModuleBindingContext,
    ModuleRoutingProfile,
    ModuleTriggerSignal,
    PromptContribution,
    ToolRegistration,
    TrajectoryViewKind,
    TurnSignalSummary,
)
from openjiuwen.harness.rails.evolution.manager.unified_rail import UnifiedEvolutionRail

__all__ = [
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
    "UnifiedEvolutionRail",
    "UnifiedTriggerGate",
]
