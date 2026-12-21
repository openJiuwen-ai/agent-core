# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Core value objects, enums, and contracts for the unified evolution manager."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Literal, Mapping

from openjiuwen.agent_evolving.trajectory.model import Trajectory


class InteractionMode(str, Enum):
    """Execution and user-interaction strategy declared by an EvolutionModule."""

    ASK_BEFORE_RUN = "ask_before_run"
    SILENT_EXECUTE = "silent_execute"


class TrajectoryViewKind(str, Enum):
    """Granularity of the trajectory window requested by an EvolutionModule."""

    INVOKE_LOCAL = "invoke_local"
    SESSION_WINDOW = "session_window"


@dataclass(frozen=True)
class ToolRegistration:
    """Declarative registration entry for a tool owned by an EvolutionModule."""

    tool: Any
    direct_exposure: bool = False
    internal_silent: bool = False

    @property
    def tool_name(self) -> str:
        """Return the registered tool name."""
        card = getattr(self.tool, "card", None)
        name = getattr(card, "name", None)
        if name:
            return str(name)
        return str(getattr(self.tool, "name", "") or "")


@dataclass(frozen=True)
class PromptContribution:
    """Optional standing prompt section contributed by an EvolutionModule."""

    section_name: str
    content: dict[str, str]
    priority: int = 80


@dataclass(frozen=True)
class HistoryAttachmentContribution:
    """Optional history attachment contributed by an EvolutionModule (e.g. TTSE catalog)."""

    attachment_id: str
    content: str
    role: str = "history"
    priority: int = 200
    content_kind: str = "text/markdown"
    source: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)

    @property
    def section(self) -> str:
        """Canonical PromptAttachmentManager section name."""
        return self.attachment_id


@dataclass(frozen=True)
class ModuleRoutingProfile:
    """Compact declarative routing descriptor assembled into the unified prompt."""

    module_id: str
    display_name: str
    interaction_mode: InteractionMode
    scope_summary: str
    when_to_trigger: str
    when_to_skip: str
    action_instruction: str
    dispatch_tool_name: str | None = None
    priority: int = 100


@dataclass(frozen=True)
class TurnSignalSummary:
    """Per-turn objective features extracted once by SharedTrajectoryHub."""

    session_id: str
    scope_key: tuple[str, ...]
    turn_index: int
    turns_since_last_check: int
    is_follow_up: bool
    run_kind: str
    invoke_tool_calls: int
    has_execution_failure: bool
    skill_tools_used: tuple[str, ...] = ()
    silent_dispatched_modules: frozenset[str] = frozenset()
    assistant_output: str = ""
    invoke_trajectory: Trajectory | None = None
    session_trajectory: Trajectory | None = None


@dataclass(frozen=True)
class ModuleTriggerSignal:
    """Deterministic zero-LLM trigger signal reported by one EvolutionModule."""

    module_id: str
    should_trigger: bool
    reason: str = ""
    high_priority: bool = False
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class GateDecision:
    """Strict binary decision produced by UnifiedTriggerGate."""

    should_trigger: bool
    reasons: tuple[str, ...] = ()
    skipped_reason: str = ""
    handled_module_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class FrozenTrajectorySnapshot:
    """Immutable trajectory and projected messages snapshot for isolated execution."""

    snapshot_id: str
    session_id: str
    view_kind: TrajectoryViewKind
    trajectory: Trajectory
    messages: tuple[dict[str, Any], ...]
    created_at_iso: str
    extra: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ExplicitTriggerRequest:
    """Unified explicit trigger request from slash commands, diagnosis, or benchmarks."""

    action: str = "run"
    session_id: str = ""
    execution_mode: Literal["agent", "pipeline"] = "agent"
    payload: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ExplicitTriggerResult:
    """Unified explicit trigger response contract."""

    accepted: bool
    status: Literal["accepted", "completed", "skipped", "rejected", "error"]
    message: str = ""
    data: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DispatchReceipt:
    """Synchronous receipt returned immediately when scheduling a silent evolution task."""

    accepted: bool
    task_id: str
    module_id: str
    status: Literal[
        "accepted",
        "rejected_closing",
        "rejected_disabled",
        "rejected_queue_full",
    ] = "accepted"
    reason: str = ""


@dataclass(frozen=True)
class MaintenanceContext:
    """Context passed to modules on periodic post-turn maintenance ticks."""

    session_id: str
    scope_key: tuple[str, ...]
    turn_index: int
    summary: TurnSignalSummary
    manager: Any = None
    session: Any = None


@dataclass(frozen=True)
class ModuleBindingContext:
    """Context provided when binding tools or subagents for a module onto an agent."""

    agent: Any
    manager: Any
    language: str = "cn"
    agent_id: str | None = None


__all__ = [
    "DispatchReceipt",
    "ExplicitTriggerRequest",
    "ExplicitTriggerResult",
    "FrozenTrajectorySnapshot",
    "GateDecision",
    "HistoryAttachmentContribution",
    "InteractionMode",
    "MaintenanceContext",
    "ModuleBindingContext",
    "ModuleRoutingProfile",
    "ModuleTriggerSignal",
    "PromptContribution",
    "ToolRegistration",
    "TrajectoryViewKind",
    "TurnSignalSummary",
]
