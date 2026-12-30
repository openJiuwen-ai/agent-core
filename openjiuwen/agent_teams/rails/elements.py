# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Manifest declarations for the built-in team rails.

The team rails (tool / policy / workspace / tool-approval / plan-mode /
reliability / debate-round-cap) plus ``core.team.observability`` are declared here as
``@harness_element`` factories so they assemble through the same provider
path as every other DeepAgent capability — no more hand-``new`` +
``TeamHarness.build`` named params + closure ``add_rail``.

Construction split (mirrors swarm's param-vs-context convention):
- **params** (``param_field``): serializable static config the configurator
  bakes into ``RailSpec.params`` (lifecycle / teammate_mode / team_name / ...).
- **context attrs** (``context_field``): per-member environment values that
  ``setup_agent`` fills on the ``BuildContext`` via ``derive`` (role /
  member_name / language).
- **live handles**: ``team_backend`` / ``workspace_manager`` / ``messager`` /
  callbacks — runtime plumbing the configurator injects into
  ``context.extras``; the factories read them directly via the
  ``team_context`` accessors and do NOT model them in the input schema.

Each factory mints a fresh rail on every native rebuild — rails are never
cached. State that must survive a rebuild lives in a reused object injected on
the build context (e.g. ``reliability_components``) and passed into the fresh
rail's constructor. Returning ``None`` gates the rail out for this member.
"""
from __future__ import annotations

from typing import Any, Optional

from openjiuwen.agent_teams.harness.manifest import (
    ConstructionInput,
    ElementKind,
    context_field,
    harness_element,
    param_field,
)
from openjiuwen.harness.manifest.builtin_elements import (
    OBSERVABILITY,
    observability_dependency_installed,
)
from openjiuwen.agent_teams.rails.team_context import (
    get_delivery_verification_sysop_factory,
    get_messager,
    get_model_allocator,
    get_on_teammate_created,
    get_reliability_components,
    get_swarmflow_budget,
    get_swarmflow_concurrency_governor,
    get_swarmflow_human_base_spec,
    get_swarmflow_model_resolver,
    get_swarmflow_worker_base_spec,
    get_team_backend,
    get_workspace_manager,
)

# Element names (the RailSpec ``type`` values). The team rails live under the
# ``core.team.*`` namespace — the ``core.`` layer prefix plus a ``team`` group —
# parallel to a platform's ``swarm.*`` namespace. The agent-tier span itself is
# not declared here: it is ``core.observability``, a harness builtin every agent
# gets, and ``core.team.observability`` only layers the team identity onto it.
TEAM_TOOL = "core.team.tool"
TEAM_POLICY = "core.team.policy"
TEAM_WORKSPACE = "core.team.workspace"
TEAM_TOOL_APPROVAL = "core.team.tool_approval"
TEAM_PLAN_MODE = "core.team.plan_mode"
TEAM_RELIABILITY = "core.team.reliability"
TEAM_DEBATE_ROUND_CAP = "core.team.debate_round_cap"
TEAM_SESSION_BUDGET = "core.team.session_budget"
TEAM_SKILL_USE = "core.team.skill_use"
TEAM_DELIVERY_HARDENING = "core.team.delivery_hardening"
TEAM_OBSERVABILITY = "core.team.observability"


# ---------------------------------------------------------------------------
# team.tool — TeamToolRail
# ---------------------------------------------------------------------------


class TeamToolInput(ConstructionInput):
    """Construction inputs for the team coordination tool rail."""

    role: str = context_field(attr="role", default="leader", description="Team role value.")
    member_name: str = context_field(attr="member_name", default="", description="Member name.")
    language: str = context_field(attr="language", default="cn", description="Resolved language code.")
    teammate_mode: str = param_field(default="build_mode", description="Member execution mode.")
    dispatch_mode: str = param_field(default="autonomous", description="How tasks reach members.")
    lifecycle: str = param_field(default="temporary", description="Team lifecycle (temporary / persistent).")
    exclude_tools: list[str] = param_field(default_factory=list, description="Tool names to exclude.")
    qualify_ids: bool = param_field(default=False, description="Suffix tool ids per member (inprocess spawn).")
    team_name: str = param_field(default="default", description="Team name.")
    team_permissions_enabled: bool = param_field(
        default=False,
        description="Team permission toggle (enable_permissions from TeamAgentSpec).",
    )


@harness_element(
    kind=ElementKind.RAIL,
    name=TEAM_TOOL,
    description="Registers role-appropriate team coordination tools on the agent.",
    input_model=TeamToolInput,
)
def build_team_tool_rail(params: dict[str, Any], context: Any) -> Any:
    """Build the team coordination tool rail (gated on a team backend)."""
    backend = get_team_backend(context)
    if backend is None:
        return None
    from openjiuwen.agent_teams.rails.team_tool_rail import TeamToolRail

    inp = TeamToolInput.resolve(params, context)
    allocator = get_model_allocator(context)
    model_config_allocator = allocator.allocate if allocator is not None else None
    return TeamToolRail(
        team_backend=backend,
        role=inp.role,
        teammate_mode=inp.teammate_mode,
        dispatch_mode=inp.dispatch_mode,
        lifecycle=inp.lifecycle,
        language=inp.language,
        on_teammate_created=get_on_teammate_created(context),
        model_config_allocator=model_config_allocator,
        exclude_tools=set(inp.exclude_tools) or None,
        workspace_manager=get_workspace_manager(context),
        qualify_ids=inp.qualify_ids,
        team_name=inp.team_name,
        member_name=inp.member_name,
        messager=get_messager(context),
        swarmflow_model_resolver=get_swarmflow_model_resolver(context),
        swarmflow_worker_base_spec=get_swarmflow_worker_base_spec(context),
        swarmflow_human_base_spec=get_swarmflow_human_base_spec(context),
        swarmflow_concurrency_governor=get_swarmflow_concurrency_governor(context),
        swarmflow_budget=get_swarmflow_budget(context),
        team_permissions_enabled=inp.team_permissions_enabled,
    )


# ---------------------------------------------------------------------------
# team.policy — TeamPolicyRail
# ---------------------------------------------------------------------------


class TeamPolicyInput(ConstructionInput):
    """Construction inputs for the team policy / prompt rail."""

    team_name: str = param_field(default="", description="Owning team.")

    role: str = context_field(attr="role", default="leader", description="Team role value.")
    member_name: str = context_field(attr="member_name", default="", description="Member name.")
    language: str = context_field(attr="language", default="cn", description="Resolved language code.")
    display_name: str = param_field(default="", description="Human-readable member label (own identity).")
    member_workspace_path: Optional[str] = param_field(
        default=None,
        description="The member's own artifact directory (own identity).",
    )
    prompt: str = param_field(default="", description="Member-private working agreement (own prompt only).")
    lifecycle: str = param_field(default="temporary", description="Team lifecycle.")
    teammate_mode: str = param_field(default="build_mode", description="Member execution mode.")
    team_mode: str = param_field(default="default", description="Team operating mode.")
    dispatch_mode: str = param_field(default="autonomous", description="How tasks reach members.")
    base_prompt: Optional[str] = param_field(default=None, description="User-supplied base system prompt.")
    team_workspace_mount: Optional[str] = param_field(default=None, description="Team workspace mount path.")
    team_workspace_path: Optional[str] = param_field(default=None, description="Team workspace root path.")
    expose_human_agents_to_teammates: bool = param_field(
        default=False,
        description="Whether teammates see the concrete human-agent roster.",
    )


@harness_element(
    kind=ElementKind.RAIL,
    name=TEAM_POLICY,
    description="Injects team-specific PromptSections into the system prompt builder.",
    input_model=TeamPolicyInput,
)
def build_team_policy_rail(params: dict[str, Any], context: Any) -> Any:
    """Build the team policy rail (always mounted)."""
    from openjiuwen.agent_teams.rails.team_policy_rail import TeamPolicyRail
    from openjiuwen.agent_teams.schema.team import TeamRole

    inp = TeamPolicyInput.resolve(params, context)
    return TeamPolicyRail(
        team_name=inp.team_name,
        role=TeamRole(inp.role),
        member_prompt=inp.prompt,
        member_name=inp.member_name or None,
        display_name=inp.display_name,
        member_workspace_path=inp.member_workspace_path,
        lifecycle=inp.lifecycle,
        teammate_mode=inp.teammate_mode,
        language=inp.language,
        team_mode=inp.team_mode,
        dispatch_mode=inp.dispatch_mode,
        base_prompt=inp.base_prompt,
        team_workspace_mount=inp.team_workspace_mount,
        team_workspace_path=inp.team_workspace_path,
        team_backend=get_team_backend(context),
        expose_human_agents_to_teammates=inp.expose_human_agents_to_teammates,
    )


# ---------------------------------------------------------------------------
# team.workspace — TeamWorkspaceRail
# ---------------------------------------------------------------------------


class TeamWorkspaceInput(ConstructionInput):
    """Construction inputs for the team workspace rail."""

    member_name: str = context_field(attr="member_name", default="", description="Member name.")


@harness_element(
    kind=ElementKind.RAIL,
    name=TEAM_WORKSPACE,
    description="Shared-workspace prompt + meta rail (gated on a workspace manager).",
    input_model=TeamWorkspaceInput,
)
def build_team_workspace_rail(params: dict[str, Any], context: Any) -> Any:
    """Build the team workspace rail (gated on a workspace manager)."""
    workspace_manager = get_workspace_manager(context)
    if workspace_manager is None:
        return None
    from openjiuwen.agent_teams.team_workspace.rails import TeamWorkspaceRail

    inp = TeamWorkspaceInput.resolve(params, context)
    return TeamWorkspaceRail(workspace_manager, inp.member_name)


# ---------------------------------------------------------------------------
# team.tool_approval — TeamToolApprovalRail
# ---------------------------------------------------------------------------


class TeamToolApprovalInput(ConstructionInput):
    """Construction inputs for the teammate tool-approval rail."""

    member_name: str = context_field(attr="member_name", default="", description="Member name.")
    team_name: str = param_field(default="default", description="Team name.")
    leader_member_name: str = param_field(default="", description="Leader member name.")
    tool_names: list[str] = param_field(default_factory=list, description="Tools that require approval.")


@harness_element(
    kind=ElementKind.RAIL,
    name=TEAM_TOOL_APPROVAL,
    description="Leader-mediated approval gate for teammate tool calls.",
    input_model=TeamToolApprovalInput,
)
def build_team_tool_approval_rail(params: dict[str, Any], context: Any) -> Any:
    """Build the tool-approval rail (gated on backend + messager + tool list)."""
    backend = get_team_backend(context)
    messager = get_messager(context)
    inp = TeamToolApprovalInput.resolve(params, context)
    if backend is None or messager is None or not inp.tool_names:
        return None
    from openjiuwen.agent_teams.rails.tool_approval_rail import TeamToolApprovalRail

    return TeamToolApprovalRail(
        team_name=inp.team_name,
        member_name=inp.member_name,
        db=backend.db,
        messager=messager,
        leader_member_name=inp.leader_member_name,
        tool_names=inp.tool_names,
    )


# ---------------------------------------------------------------------------
# team.plan_mode — TeamPlanModeRail
# ---------------------------------------------------------------------------


class TeamPlanModeInput(ConstructionInput):
    """Construction inputs for the team plan-mode rail."""

    language: str = context_field(attr="language", default="cn", description="Resolved language code.")


@harness_element(
    kind=ElementKind.RAIL,
    name=TEAM_PLAN_MODE,
    description="team.plan leader prompt overlay for the generic plan-mode mechanics.",
    input_model=TeamPlanModeInput,
)
def build_team_plan_mode_rail(params: dict[str, Any], context: Any) -> Any:
    """Build the team plan-mode rail."""
    from openjiuwen.agent_teams.rails.team_plan_mode_rail import TeamPlanModeRail

    inp = TeamPlanModeInput.resolve(params, context)
    return TeamPlanModeRail(language=inp.language)


# ---------------------------------------------------------------------------
# team.reliability — ReliabilityRail
# ---------------------------------------------------------------------------


class TeamReliabilityInput(ConstructionInput):
    """Construction inputs for the proactive reliability rail."""

    member_name: str = context_field(attr="member_name", default="", description="Member name.")
    reliability_cfg: dict = param_field(default_factory=dict, description="Serialized ReliabilityConfig.")
    team_name: str = param_field(default="default", description="Team name.")
    sender_id: str = param_field(default="", description="Anomaly event sender id.")
    is_leader: bool = param_field(default=False, description="Whether this member is the leader.")


@harness_element(
    kind=ElementKind.RAIL,
    name=TEAM_RELIABILITY,
    description="Proactive reliability monitoring rail (gated on a config).",
    input_model=TeamReliabilityInput,
)
def build_team_reliability_rail(params: dict[str, Any], context: Any) -> Any:
    """Build the reliability rail, wrapping the reused components when present."""
    inp = TeamReliabilityInput.resolve(params, context)
    if not inp.reliability_cfg:
        return None
    from openjiuwen.agent_teams.reliability.factory import (
        build_reliability_components,
        reliability_rail_from_components,
    )

    # The stateful core (detector windows, remediator, leader sink) is built once
    # by the configurator and injected; wrap it in a fresh rail each cycle. The
    # fallback rebuilds from params for contexts without injected components
    # (e.g. a cross-process member configured outside this build context).
    components = get_reliability_components(context)
    if components is None:
        from openjiuwen.agent_teams.reliability.config import ReliabilityConfig

        cfg = ReliabilityConfig.model_validate(inp.reliability_cfg)
        components = build_reliability_components(
            cfg,
            member_name=inp.member_name,
            messager=get_messager(context),
            team_name=inp.team_name,
            sender_id=inp.sender_id,
            is_leader=inp.is_leader,
        )
    return reliability_rail_from_components(components)


# ---------------------------------------------------------------------------
# team.debate_round_cap - autonomous debate convergence
# ---------------------------------------------------------------------------


class TeamDebateRoundCapInput(ConstructionInput):
    """Construction inputs for the autonomous debate rail."""

    role: str = context_field(attr="role", default="teammate", description="Team role value.")
    member_name: str = context_field(attr="member_name", default="", description="Member name.")
    language: str = context_field(attr="language", default="cn", description="Resolved language code.")
    max_debate_rounds: int = param_field(default=0, description="Per-teammate debate send ceiling.")
    team_name: str = param_field(default="default", description="Team name.")


@harness_element(
    kind=ElementKind.RAIL,
    name=TEAM_DEBATE_ROUND_CAP,
    description="Per-teammate send_message ceiling for interactive debate.",
    input_model=TeamDebateRoundCapInput,
)
def build_team_debate_round_cap_rail(params: dict[str, Any], context: Any) -> Any:
    """Build the enabled Leader or teammate rail when handles are available."""
    from openjiuwen.agent_teams.rails.debate_round_cap_rail import DebateRoundCapRail
    from openjiuwen.agent_teams.schema.team import TeamRole

    inp = TeamDebateRoundCapInput.resolve(params, context)
    if inp.max_debate_rounds < 1 or inp.role not in {
        TeamRole.LEADER.value,
        TeamRole.TEAMMATE.value,
    }:
        return None
    backend = get_team_backend(context)
    if backend is None or not inp.member_name:
        return None
    return DebateRoundCapRail(
        max_debate_rounds=inp.max_debate_rounds,
        team_backend=backend,
        member_name=inp.member_name,
        role=TeamRole(inp.role),
        language=inp.language,
    )


# ---------------------------------------------------------------------------
# team.session_budget — team-session rounds/messages/token ceilings
# ---------------------------------------------------------------------------


class TeamSessionBudgetInput(ConstructionInput):
    """Construction inputs for the session budget rail."""

    role: str = context_field(attr="role", default="teammate", description="Team role value.")
    member_name: str = context_field(attr="member_name", default="", description="Member name.")
    language: str = context_field(attr="language", default="cn", description="Resolved language code.")
    max_total_rounds: Optional[int] = param_field(
        default=None,
        description="Team-session ceiling on delivering mailbox drains.",
    )
    max_total_messages: Optional[int] = param_field(
        default=None,
        description="Team-session ceiling on successful send_message calls.",
    )
    token_budget: Optional[int] = param_field(
        default=None,
        description="Team-session ceiling on cumulative LLM input tokens.",
    )


@harness_element(
    kind=ElementKind.RAIL,
    name=TEAM_SESSION_BUDGET,
    description="Team-session rounds/messages/token ceilings (autonomous runaway guard).",
    input_model=TeamSessionBudgetInput,
)
def build_team_session_budget_rail(params: dict[str, Any], context: Any) -> Any:
    """Build the session budget rail when at least one ceiling is configured."""
    from openjiuwen.agent_teams.rails.session_budget_rail import SessionBudgetRail
    from openjiuwen.agent_teams.schema.team import TeamRole

    inp = TeamSessionBudgetInput.resolve(params, context)
    ceilings = (inp.max_total_rounds, inp.max_total_messages, inp.token_budget)
    if all(value is None for value in ceilings) or inp.role not in {
        TeamRole.LEADER.value,
        TeamRole.TEAMMATE.value,
    }:
        return None
    backend = get_team_backend(context)
    if backend is None or not inp.member_name:
        return None
    return SessionBudgetRail(
        max_total_rounds=inp.max_total_rounds,
        max_total_messages=inp.max_total_messages,
        token_budget=inp.token_budget,
        team_backend=backend,
        member_name=inp.member_name,
        role=TeamRole(inp.role),
        language=inp.language,
    )


# ---------------------------------------------------------------------------
# core.team.observability — TeamObservabilityRail
# ---------------------------------------------------------------------------


@harness_element(
    kind=ElementKind.RAIL,
    name=TEAM_OBSERVABILITY,
    description="Layers the team identity onto the agent span (pairs with core.observability).",
)
def build_team_observability_rail(params: dict[str, Any], context: Any) -> Any:
    """Build a TeamObservabilityRail when observability is available and on.

    Two gates, in order: the optional ``observability`` extra must be
    installed (``observability_dependency_installed``), and observability
    must be initialized (``maybe_team_observability_rail``, the shared guard).
    Returns ``None`` for either, making this a safe unconditional addition
    to any spec's ``rails`` list — the provider handles the on/off logic
    itself.

    This rail contributes only the ``agentteam.*`` block and the trace output;
    the agent span it annotates comes from ``core.observability``, which every
    team member spec mounts alongside it.
    """
    del params, context
    if not observability_dependency_installed():
        return None

    from openjiuwen.agent_teams.observability.rail import maybe_team_observability_rail

    return maybe_team_observability_rail()


# ---------------------------------------------------------------------------
# team.skill_use — TeamSkillUseRail
# ---------------------------------------------------------------------------


class TeamSkillUseInput(ConstructionInput):
    """Construction inputs for the team Skill rail."""

    role: str = context_field(attr="role", default="teammate", description="Team role value.")

    member_name: str = context_field(attr="member_name", default="", description="Member name.")
    team_name: str = param_field(default="default", description="Team name.")
    skills_dir: list[str] = param_field(
        default_factory=list,
        description="Shared Skill library roots; empty resolves the single global library.",
    )
    member_visibility_path: str = param_field(
        default="",
        description="Member Skill visibility declaration path (at the member workspace root).",
    )
    team_visibility_path: str = param_field(
        default="",
        description="Team Skill visibility declaration path; empty composes the member document alone.",
    )
    bootstrap_allow: list[str] = param_field(
        default_factory=list,
        description="Seed allow-list taken from agents.<role>.skills, applied only once.",
    )
    skill_mode: str = param_field(default="all", description="Skill expose mode (all / auto_list).")
    include_tools: bool = param_field(
        default=False,
        description="Whether the rail registers its own read_file / bash fallback tools.",
    )


@harness_element(
    kind=ElementKind.RAIL,
    name=TEAM_SKILL_USE,
    description="Skill rail over the single shared library, narrowed by member + team visibility.",
    input_model=TeamSkillUseInput,
)
def build_team_skill_use_rail(params: dict[str, Any], context: Any) -> Any:
    """Build the team Skill rail (gated on a member declaration path)."""
    inp = TeamSkillUseInput.resolve(params, context)
    if not inp.member_visibility_path or not inp.member_name:
        return None
    from openjiuwen.agent_teams.paths import global_skills_dir
    from openjiuwen.agent_teams.rails.team_skill_use_rail import create_team_skill_use_rail

    skills_dir = [str(path) for path in inp.skills_dir] or [str(global_skills_dir())]
    return create_team_skill_use_rail(
        is_leader=inp.role == "leader",
        member_name=inp.member_name,
        team_name=inp.team_name,
        member_visibility_path=inp.member_visibility_path,
        team_visibility_path=inp.team_visibility_path or None,
        skills_dir=skills_dir,
        bootstrap_allow=list(inp.bootstrap_allow),
        skill_mode=inp.skill_mode,
        include_tools=inp.include_tools,
    )


# ---------------------------------------------------------------------------
# core.team.delivery_hardening — DeliveryHardeningRail
# ---------------------------------------------------------------------------


class TeamDeliveryHardeningInput(ConstructionInput):
    """Construction inputs for the protected-delivery hardening rail."""

    role: str = context_field(attr="role", default="teammate", description="Team role value.")
    member_name: str = context_field(attr="member_name", default="", description="Member name.")
    team_name: str = param_field(default="default", description="Team name.")
    dispatch_mode: str = param_field(default="autonomous", description="How tasks reach members.")
    workspace_root: Optional[str] = param_field(
        default=None,
        description="Workspace searched for the light decision (defaults to team workspace).",
    )


@harness_element(
    kind=ElementKind.RAIL,
    name=TEAM_DELIVERY_HARDENING,
    description="Auto-register / observe / read-only-verify an explicit protected delivery.",
    input_model=TeamDeliveryHardeningInput,
)
def build_team_delivery_hardening_rail(params: dict[str, Any], context: Any) -> Any:
    """Build the delivery hardening rail (autonomous leader / teammate only).

    The rail is a no-op at every hook unless the request explicitly selected
    and loaded ``deliberative-delivery``; mounting it does not add a prompt
    section, a tool, or an event to the ordinary path.
    """
    from openjiuwen.agent_teams.schema.team import TeamRole

    inp = TeamDeliveryHardeningInput.resolve(params, context)
    if inp.dispatch_mode == "scheduled" or inp.role not in {
        TeamRole.LEADER.value,
        TeamRole.TEAMMATE.value,
    }:
        return None
    backend = get_team_backend(context)
    if backend is None or not inp.member_name:
        return None
    from openjiuwen.agent_teams.delivery.rail import DeliveryHardeningRail

    return DeliveryHardeningRail(
        team_backend=backend,
        team_name=inp.team_name,
        member_name=inp.member_name,
        role=inp.role,
        workspace_root=inp.workspace_root,
        project_root=getattr(context, "project_dir", None),
        verification_sysop_factory=get_delivery_verification_sysop_factory(context),
    )


__all__ = [
    "TEAM_TOOL",
    "TEAM_POLICY",
    "TEAM_WORKSPACE",
    "TEAM_TOOL_APPROVAL",
    "TEAM_PLAN_MODE",
    "TEAM_RELIABILITY",
    "TEAM_DEBATE_ROUND_CAP",
    "TEAM_SESSION_BUDGET",
    "TEAM_SKILL_USE",
    "TEAM_DELIVERY_HARDENING",
    "TEAM_OBSERVABILITY",
    "OBSERVABILITY",
    "observability_dependency_installed",
]
