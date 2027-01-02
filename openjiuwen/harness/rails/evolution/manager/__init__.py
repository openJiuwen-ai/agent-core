# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unified online evolution manager package."""

from importlib import import_module
from typing import TYPE_CHECKING

from openjiuwen.harness.rails.evolution.manager.manager import EvolutionManager
from openjiuwen.harness.rails.evolution.manager.module import EvolutionModule
from openjiuwen.harness.rails.evolution.manager.modules import (
    SKILL_CREATE_MODULE_ID,
    SKILL_EVOLUTION_MODULE_ID,
    SkillCreateModule,
    SkillEvolutionModule,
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
from openjiuwen.harness.task_loop.loop_queues import (
    FOLLOW_UP_ROUND_BOUNDARY_EVENT,
    FOLLOW_UP_SOURCE_EVOLUTION_SELF_CHECK,
)

if TYPE_CHECKING:
    from openjiuwen.harness.rails.evolution.manager.modules.ttse import (
        TTSE_COMMIT_TOOL_NAME,
        TTSE_MODULE_ID,
        TTSEEvolutionModule,
    )

__all__ = [
    "DispatchReceipt",
    "EvolutionManager",
    "EvolutionModule",
    "EvolutionPromptBuilder",
    "EvolutionRegistry",
    "ExplicitTriggerRequest",
    "ExplicitTriggerResult",
    "FOLLOW_UP_ROUND_BOUNDARY_EVENT",
    "FOLLOW_UP_SOURCE_EVOLUTION_SELF_CHECK",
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

_LAZY_ATTRS = {
    "TTSE_COMMIT_TOOL_NAME": (
        "openjiuwen.harness.rails.evolution.manager.modules.ttse",
        "TTSE_COMMIT_TOOL_NAME",
    ),
    "TTSE_MODULE_ID": (
        "openjiuwen.harness.rails.evolution.manager.modules.ttse",
        "TTSE_MODULE_ID",
    ),
    "TTSEEvolutionModule": (
        "openjiuwen.harness.rails.evolution.manager.modules.ttse",
        "TTSEEvolutionModule",
    ),
}


def __getattr__(name: str):
    """Load optional evolution manager exports on demand."""
    target = _LAZY_ATTRS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(import_module(module_name), attr_name)
    globals()[name] = value
    return value


def __dir__():
    return sorted({*globals().keys(), *_LAZY_ATTRS})
