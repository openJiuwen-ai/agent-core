# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Typed inputs and outputs of the team extension events.

The events framework types ``EventInput`` / ``EventOutput`` as plain object
aliases, so these models are self-contained frozen dataclasses: the bus hands
them to matchers and handlers as-is, and business entries validate the final
output type after the chain returns.

Three events are covered here: ``team.monitor_event`` (public monitor
notifications), ``team.build_policy`` (policy section assembly) and
``team.build_reliability`` (detector factory set assembly). The read-only
config snapshots ``TeamPolicyContext`` / ``TeamReliabilityContext`` are not
event inputs — the build entry binds them per call and handlers read them
through ``ops.team.policy_context()`` / ``ops.team.reliability_context()``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable

from openjiuwen.agent_teams.monitor.models import MonitorEvent
from openjiuwen.agent_teams.schema.team import TeamRole
from openjiuwen.core.single_agent.prompts.builder import PromptSection

if TYPE_CHECKING:
    from openjiuwen.agent_teams.reliability.config import (
        DetectorsConfig,
        RemediationPolicyConfig,
        RestartIntensityConfig,
    )
    from openjiuwen.agent_teams.reliability.detectors.base import Detector
    from openjiuwen.agent_teams.reliability.signals import SignalKind


@dataclass(frozen=True, slots=True)
class TeamMonitorEventInput:
    """One public monitor notification delivered to the extension chain.

    ``member_name`` mirrors ``monitor_event.member_name``: the member the
    notification is *about*, never the receiver and never inferred from a
    sender or recipient field. The internal ``EventMessage`` never crosses
    this boundary.
    """

    team_name: str
    member_name: str | None
    monitor_event: MonitorEvent


@dataclass(frozen=True, slots=True)
class TeamMonitorEventOutput:
    """Marker that the notification chain finished.

    Says nothing about which handlers ran — the chain may short-circuit, so
    completed output does not imply every subscriber observed the event.
    """


@dataclass(frozen=True, slots=True)
class TeamPolicyBuildInput:
    """The build target of one policy build.

    A matching key, not a config carrier: it names the team, the role and
    (when already determined) the member whose policy is being built.
    ``workspace_prompt_variant`` says which consumer the sections are for
    ("native" in-process members, "external" CLI members — the teammate
    role policy picks its template variant from it). The effective config
    the sections must reflect is bound separately as a
    :class:`TeamPolicyContext` at the build entry.
    """

    team_name: str
    role: TeamRole
    member_name: str | None = None
    workspace_prompt_variant: str = "native"


@dataclass(frozen=True, slots=True)
class TeamPolicyBuildOutput:
    """The assembled policy sections of one build.

    Sections carry stable names (the ``team_*`` section-name constants);
    the build entry validates structure, names and reserved boundaries
    before installing them. Installing the sections into a model context
    is the caller's business, not part of this output.
    """

    sections: tuple[PromptSection, ...]


@dataclass(frozen=True, slots=True)
class TeamPolicyContext:
    """Read-only snapshot of the effective config for one policy build.

    Captures *effective* values, not spec ceilings: ``hitt_enabled`` for
    instance comes from the running team backend, and ``base_prompt`` /
    ``swarmflow_enabled`` / ``expose_human_agents_to_teammates`` reflect
    what the built sections must actually say. The default builder and any
    extension handler read the same snapshot so both build from one truth;
    nothing here is mutable by a handler.
    """

    language: str = "cn"
    lifecycle: str = "temporary"
    team_mode: str = "default"
    dispatch_mode: str = "autonomous"
    teammate_mode: str = "build_mode"
    bootstrap_mode: str = "leader"
    hitt_enabled: bool = False
    base_prompt: str | None = None
    swarmflow_enabled: bool = False
    expose_human_agents_to_teammates: bool = False
    member_messaging: bool = False
    member_subtasks: bool = False
    task_verification: bool = True
    bound_group_name: str | None = None


@dataclass(frozen=True, slots=True)
class TeamReliabilityBuildInput:
    """The build target of one reliability build.

    A matching key, not a config carrier: it names the team, the role and
    the member whose detector set is being built. The effective reliability
    config is bound separately as a :class:`TeamReliabilityContext` at the
    build entry.
    """

    team_name: str
    role: TeamRole
    member_name: str | None = None


@dataclass(frozen=True, slots=True)
class TeamDetectorContext:
    """Per-member facts a detector factory instantiates against.

    ``signal_kinds`` lists the signal kinds this member's runtime actually
    produces — the reliability rail emits the lifecycle kinds, coordination
    supplies ``message``; other harnesses declare only what they really
    wire. Factories pick and instantiate detectors from it; they never
    assume the full native set.
    """

    member_name: str
    signal_kinds: frozenset["SignalKind"]


@dataclass(frozen=True, slots=True)
class TeamReliabilityFactoryContribution:
    """One detector factory contributed to a reliability build.

    ``create`` returns a fresh detector instance per member — detectors are
    stateful (windows / histories), so a shared instance is a contract
    violation, not an optimization. ``name`` is the contribution's stable
    identifier (plugin-namespace-prefixed when a plugin contributes it);
    it must be unique within one build's output.
    """

    name: str
    create: Callable[["TeamDetectorContext"], "Detector"]


@dataclass(frozen=True, slots=True)
class TeamReliabilityBuildOutput:
    """The detector factory set of one reliability build.

    The build entry validates the set (types, name uniqueness) and then
    instantiates one detector per contribution for this member; anomaly
    handling (monitor / remediation / reporting) stays the existing
    reliability path and is not part of this output.
    """

    factories: tuple[TeamReliabilityFactoryContribution, ...]


@dataclass(frozen=True, slots=True)
class TeamReliabilityContext:
    """Read-only snapshot of the effective reliability config for one build.

    The effective values the detectors were configured from: the default
    CORE factory set and any handler read the same snapshot so both build
    from one truth; nothing here is mutable by a handler. ``frozen`` only
    protects field rebinding, so the mutable pydantic config sections are
    deep-copied on construction — a handler holding this snapshot cannot
    reach the host's ``spec.reliability`` through shared references.
    """

    enabled: bool = False
    monitor_roles: tuple[str, ...] = ("leader", "teammate")
    detectors: "DetectorsConfig | None" = None
    policy: "RemediationPolicyConfig | None" = None
    restart_intensity: "RestartIntensityConfig | None" = None

    def __post_init__(self) -> None:
        """Deep-copy the mutable config sections; the snapshot owns them."""
        for field_name in ("detectors", "policy", "restart_intensity"):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, value.model_copy(deep=True))


@dataclass(frozen=True, slots=True)
class TeamHarnessCreateInput:
    """The creation target of one member harness build.

    ``config`` is the creation config in mapping form — the generic keys
    (cwd / env / inherit_process_env / skills / skill_conflict, plus
    cli_path / system_prompt_mode when configured). ``env`` carries only
    the host-declared environment (the team join descriptor plus the
    spec's ``extra_env``), never the inherited process environment.
    Handlers on the chain may rewrite the values of keys already present
    or add new ones; the supplying handler decides what it consumes.
    Team identity, host permissions, sessions, credentials and
    checkpoints never appear here.
    """

    team_name: str
    member_name: str | None
    provider: str
    config: dict[str, Any]


@dataclass(frozen=True, slots=True)
class TeamHarnessCreateOutput:
    """The unstarted harness instance of one member harness build.

    The returned instance satisfies the public harness protocol and is
    validated by the build entry before the member assembly adopts it:
    the team keeps owning identity, tool wiring, start, resume and stop.
    """

    harness: Any


__all__ = [
    "TeamMonitorEventInput",
    "TeamMonitorEventOutput",
    "TeamPolicyBuildInput",
    "TeamPolicyBuildOutput",
    "TeamPolicyContext",
    "TeamDetectorContext",
    "TeamHarnessCreateInput",
    "TeamHarnessCreateOutput",
    "TeamReliabilityBuildInput",
    "TeamReliabilityBuildOutput",
    "TeamReliabilityContext",
    "TeamReliabilityFactoryContribution",
]
