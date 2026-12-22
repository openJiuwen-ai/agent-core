# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""EvolutionModule protocol base class for pluggable online evolution modules."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Mapping, Sequence

from openjiuwen.core.foundation.llm.model import Model
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
from openjiuwen.harness.rails.evolution.evolution_interrupt_rail import EvolutionInterruptSpec
from openjiuwen.harness.rails.evolution.manager.types import (
    ExplicitTriggerRequest,
    ExplicitTriggerResult,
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
from openjiuwen.harness.schema.config import SubAgentConfig


class EvolutionModule(ABC):
    """Standard pluggable contract for all online evolution capabilities.

    Concrete modules declare their routing profile, runtime tools, isolated
    subagents, optional approval-interrupt specs, deterministic trigger signals,
    and lifecycle hooks without owning a dedicated TrajectorySpanProcessor
    subscription or enqueuing independent follow-up rounds.
    """

    @property
    @abstractmethod
    def module_id(self) -> str:
        """Unique stable identifier for this evolution module."""

    @property
    def interaction_mode(self) -> InteractionMode:
        """Default interaction strategy for this module."""
        return InteractionMode.ASK_BEFORE_RUN

    @property
    def required_trajectory_view(self) -> TrajectoryViewKind:
        """Trajectory granularity required by this module."""
        return TrajectoryViewKind.SESSION_WINDOW

    @property
    def enabled(self) -> bool:
        """Whether this module currently participates in routing and triggering."""
        return True

    @property
    def max_concurrent_tasks(self) -> int:
        """Maximum concurrent background tasks allowed for this module."""
        return 1

    @abstractmethod
    def get_routing_profile(self, language: str = "cn") -> ModuleRoutingProfile | None:
        """Return compact routing guidance assembled into the unified standing prompt."""

    def get_tools(self, context: ModuleBindingContext) -> Sequence[ToolRegistration]:
        """Return runtime tools to bind onto the main agent."""
        del context
        return ()

    def get_subagents(self, context: ModuleBindingContext) -> Sequence[SubAgentConfig]:
        """Return module-owned subagent configs to merge into agent.deep_config.subagents."""
        del context
        return ()

    def get_interrupt_specs(self) -> Sequence[EvolutionInterruptSpec]:
        """Return approval-interrupt specs registered into EvolutionInterruptRail."""
        return ()

    def get_prompt_contributions(
        self,
        ctx: AgentCallbackContext,
        language: str = "cn",
    ) -> Sequence[PromptContribution]:
        """Return optional extra standing prompt sections (beyond unified routing)."""
        del ctx, language
        return ()

    def get_history_attachments(
        self,
        ctx: AgentCallbackContext,
        language: str = "cn",
    ) -> Sequence[HistoryAttachmentContribution]:
        """Return optional history attachments injected before model calls."""
        del ctx, language
        return ()

    def evaluate_trigger_signal(self, summary: TurnSignalSummary) -> ModuleTriggerSignal:
        """Evaluate deterministic zero-LLM trigger signals for the completed turn."""
        del summary
        return ModuleTriggerSignal(module_id=self.module_id, should_trigger=False)

    def has_proposed_in_reply(self, assistant_output: str) -> bool:
        """Return True when the visible assistant reply already proposed this module's action."""
        del assistant_output
        return False

    def has_acted_in_turn(self, summary: TurnSignalSummary) -> bool:
        """Return True when this module already executed an active workflow in the current turn."""
        del summary
        return False

    def on_attach(self, manager: Any, agent: Any) -> None:
        """Called when the module is registered on a manager attached to an agent."""
        del manager, agent

    def on_detach(self, manager: Any, agent: Any) -> None:
        """Called when the module is unregistered or the manager detaches from an agent."""
        del manager, agent

    async def on_before_invoke(self, ctx: AgentCallbackContext) -> None:
        """Optional hook called at invoke start."""
        del ctx

    async def on_after_tool_call(
        self,
        ctx: AgentCallbackContext,
        *,
        tool_name: str,
        tool_args: Any,
        tool_result: Any,
        trajectory: Any = None,
    ) -> None:
        """Optional hook called after each tool execution (e.g. experience presentation tracking)."""
        del ctx, tool_name, tool_args, tool_result, trajectory

    async def on_turn_completed(self, summary: TurnSignalSummary) -> None:
        """Optional hook called after each task iteration turn summary is extracted."""
        del summary

    def on_blocked_turn(self, summary: TurnSignalSummary) -> None:
        """Optional hook called when a turn is skipped as non-user (follow-up/cron/heartbeat)."""
        del summary

    def on_check_completed(
        self,
        session_id: str,
        *,
        triggered_fallback: bool = False,
    ) -> None:
        """Optional hook called when an in-turn or fallback evolution check completes."""
        del session_id, triggered_fallback

    async def on_maintenance_tick(self, maint_ctx: MaintenanceContext) -> None:
        """Optional periodic maintenance hook (e.g. scoring or Auto-dream)."""
        del maint_ctx

    async def on_explicit_trigger(
        self,
        request: ExplicitTriggerRequest,
    ) -> ExplicitTriggerResult:
        """Handle explicit external trigger requests (slash commands, diagnosis, benchmarks)."""
        del request
        return ExplicitTriggerResult(
            accepted=False,
            status="rejected",
            message=f"Module '{self.module_id}' does not support explicit triggers",
        )

    def on_model_update(self, llm: Model, model: str) -> None:
        """Hot-update LLM client and model name."""
        del llm, model

    def on_language_update(self, language: str) -> None:
        """Hot-update runtime language ('cn' or 'en')."""
        del language

    def on_auto_save_update(self, auto_save: bool) -> None:
        """Hot-update auto-save policy when applicable."""
        del auto_save

    def on_sys_operation_update(self, sys_operation: Any) -> None:
        """Hot-update runtime SysOperation when injected by host or rail."""
        del sys_operation

    def on_config_update(self, config: Mapping[str, Any]) -> None:
        """Hot-update module-specific runtime configuration."""
        del config

    def evict_session(self, session_id: str) -> None:
        """Optional hook to release per-session in-memory state."""
        del session_id

    async def aclose(
        self,
        *,
        timeout: float = 30.0,
        grace_timeout: float = 5.0,
    ) -> None:
        """Release module-owned resources cleanly during unregister or shutdown."""
        del timeout, grace_timeout


__all__ = ["EvolutionModule"]
