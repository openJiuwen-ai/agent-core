# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Manifest declarations for the built-in team rails.

The seven team rails (tool / policy / workspace / tool-approval / plan-mode /
reliability / skill-use) plus ``core.team.observability`` are declared here as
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
from openjiuwen.agent_teams.rails import team_context as team_context_handles
from openjiuwen.agent_teams.rails.team_context import (
    get_expert_binding,
    get_expert_catalog,
    get_messager,
    get_reliability_components,
    get_reliability_pending,
    get_swarmflow_budget,
    get_swarmflow_concurrency_governor,
    get_swarmflow_human_base_spec,
    get_swarmflow_model_resolver,
    get_swarmflow_worker_base_spec,
    get_task_event_tracker,
    get_team_backend,
    get_workspace_manager,
)
from openjiuwen.agent_teams.schema.deep_agent_spec import RailSpec
from openjiuwen.harness.manifest.builtin_elements import (
    OBSERVABILITY,
    observability_dependency_installed,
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
TEAM_GOAL = "core.team.goal"
TEAM_RELIABILITY = "core.team.reliability"
TEAM_SKILL_USE = "core.team.skill_use"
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
    team_mode: str = param_field(default="default", description="Team operating mode.")
    bootstrap_mode: str = param_field(default="leader", description="Who materializes the team (leader / framework).")
    exclude_tools: list[str] = param_field(default_factory=list, description="Tool names to exclude.")
    qualify_ids: bool = param_field(default=False, description="Suffix tool ids per member (inprocess spawn).")
    team_name: str = param_field(default="default", description="Team name.")
    team_permissions_enabled: bool = param_field(
        default=False,
        description="Keep Leader approval replies for team permissions or legacy member requests.",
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
    return TeamToolRail(
        team_backend=backend,
        extension_bus=team_context_handles.get_extension_bus(context),
        role=inp.role,
        teammate_mode=inp.teammate_mode,
        dispatch_mode=inp.dispatch_mode,
        lifecycle=inp.lifecycle,
        team_mode=inp.team_mode,
        bootstrap_mode=inp.bootstrap_mode,
        language=inp.language,
        model_config_allocator=backend.allocate_model,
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
        expert_catalog=get_expert_catalog(context),
        expert_binding=get_expert_binding(context),
    )


# ---------------------------------------------------------------------------
# team.policy — TeamPolicyRail
# ---------------------------------------------------------------------------


class TeamPolicyInput(ConstructionInput):
    """Construction inputs for the team policy / prompt rail."""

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
    bootstrap_mode: str = param_field(default="leader", description="Who materializes the team (leader / framework).")
    base_prompt: Optional[str] = param_field(default=None, description="User-supplied base system prompt.")
    team_workspace_path: Optional[str] = param_field(default=None, description="Team workspace root path.")
    team_outputs_dir: Optional[str] = param_field(
        default=None,
        description="Shared final-deliverables directory (under team-workspace/artifacts). "
        "Surfaced in the team info body for projectless members only; None for "
        "members bound to a project.",
    )
    expose_human_agents_to_teammates: bool = param_field(
        default=False,
        description="Whether teammates see the concrete human-agent roster.",
    )
    steer_batch_size: int = param_field(
        default=2,
        description="Queued steering inputs a non-leader member takes per model call.",
    )
    fork_source: str = param_field(
        default="",
        description="Fork source member name when this member inherited context (else '').",
    )


@harness_element(
    kind=ElementKind.RAIL,
    name=TEAM_POLICY,
    description="Injects team-specific PromptSections into the system prompt builder.",
    input_model=TeamPolicyInput,
)
def build_team_policy_rail(params: dict[str, Any], context: Any) -> Any:
    """Build the team policy rail (always mounted)."""
    from openjiuwen.agent_teams.prompts.loader import make_template_loader
    from openjiuwen.agent_teams.rails.team_policy_rail import TeamPolicyRail
    from openjiuwen.agent_teams.schema.team import TeamRole

    inp = TeamPolicyInput.resolve(params, context)
    backend = get_team_backend(context)
    return TeamPolicyRail(
        role=TeamRole(inp.role),
        extension_bus=team_context_handles.get_extension_bus(context),
        member_prompt=inp.prompt,
        member_name=inp.member_name or None,
        display_name=inp.display_name,
        member_workspace_path=inp.member_workspace_path,
        lifecycle=inp.lifecycle,
        teammate_mode=inp.teammate_mode,
        language=inp.language,
        team_mode=inp.team_mode,
        dispatch_mode=inp.dispatch_mode,
        bootstrap_mode=inp.bootstrap_mode,
        base_prompt=inp.base_prompt,
        team_workspace_path=inp.team_workspace_path,
        team_outputs_dir=inp.team_outputs_dir,
        team_backend=backend,
        expose_human_agents_to_teammates=inp.expose_human_agents_to_teammates,
        steer_batch_size=inp.steer_batch_size,
        fork_source=inp.fork_source or None,
        # Bind the per-team workspace cache at construction.
        loader=make_template_loader(backend.workspace_cache if backend is not None else None,
            message_delivery_modes=getattr(backend, "enable_message_delivery_modes", False) is True),
        # Same signal the tool factory gates the ``swarmflow`` tool on, so the
        # prompt that describes the mechanism and the tool that runs it appear
        # and disappear together.
        swarmflow_enabled=get_swarmflow_model_resolver(context) is not None,
        # The bound-group section names the expert tools, so it rides the same
        # signal they are wired on: an injected expert catalog.
        bound_group_name=_expert_scope_group(context),
        task_event_tracker=get_task_event_tracker(context),
    )


def _expert_scope_group(context: Any) -> str | None:
    """The bound AgentGroup's name when the expert tools are wired, else ``None``."""
    if get_expert_catalog(context) is None:
        return None
    binding = get_expert_binding(context)
    bound = binding.bound_group if binding is not None else None
    return bound.name if bound is not None else None


# ---------------------------------------------------------------------------
# team.workspace — TeamWorkspaceRail
# ---------------------------------------------------------------------------


class TeamWorkspaceInput(ConstructionInput):
    """Construction inputs for the team workspace rail."""

    member_name: str = context_field(attr="member_name", default="", description="Member name.")
    team_outputs_dir: str = context_field(
        attr="team_outputs_dir",
        default=None,
        description="Shared final-deliverables directory the rail locks and "
        "auto-commits (team-workspace/artifacts/<date>/chat-<n>/outputs/). "
        "None for members bound to a project, in which case the rail never "
        "intercepts.",
    )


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
    return TeamWorkspaceRail(
        workspace_manager,
        inp.member_name,
        outputs_dir=inp.team_outputs_dir,
    )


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
    from openjiuwen.agent_teams.prompts.loader import make_template_loader
    from openjiuwen.agent_teams.rails.team_plan_mode_rail import TeamPlanModeRail

    inp = TeamPlanModeInput.resolve(params, context)
    backend = get_team_backend(context)
    return TeamPlanModeRail(
        language=inp.language,
        # team_plan_mode / team_plan_agent read evolved workspace values
        # through this loader.
        loader=make_template_loader(backend.workspace_cache if backend is not None else None,
            message_delivery_modes=getattr(backend, "enable_message_delivery_modes", False) is True),
    )


# ---------------------------------------------------------------------------
# team.goal — TeamGoalRail
# ---------------------------------------------------------------------------


class TeamGoalInput(ConstructionInput):
    """Construction inputs for the member goal rail (it takes none)."""


@harness_element(
    kind=ElementKind.RAIL,
    name=TEAM_GOAL,
    description="Goal mode for a member's task tools: claim opens the goal, hand-in is assessed first.",
    input_model=TeamGoalInput,
)
def build_team_goal_rail(params: dict[str, Any], context: Any) -> Any:
    """Build the member goal rail (needs the member's task manager)."""
    backend = get_team_backend(context)
    if backend is None:
        return None
    from openjiuwen.agent_teams.rails.team_goal_rail import TeamGoalRail

    return TeamGoalRail(task_manager=backend.task_manager)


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
    # by the configurator and injected; wrap it in a fresh rail each cycle. A
    # pending plan (host extension bus wired) defers that build to the first
    # invoke via PendingReliabilityRail — the synchronous factory cannot await
    # the event chain. The fallback rebuilds from params for contexts with
    # neither (e.g. a cross-process member configured outside this build
    # context).
    components = get_reliability_components(context)
    if components is not None:
        return reliability_rail_from_components(components)
    pending = get_reliability_pending(context)
    if pending is not None:
        from openjiuwen.agent_teams.reliability.pending_rail import PendingReliabilityRail

        return PendingReliabilityRail(pending)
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
# team.skill_use — TeamSkillUseRail
# ---------------------------------------------------------------------------


class TeamSkillUseInput(ConstructionInput):
    """Construction inputs for the team Skill rail."""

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
    """Build the team Skill rail (gated on a member declaration path).

    The declaration path is what makes a member addressable. Without one there
    is nothing to compose, and an unnarrowed rail over the shared library would
    be a grant by itself — so the rail is gated out instead.
    """
    inp = TeamSkillUseInput.resolve(params, context)
    if not inp.member_visibility_path or not inp.member_name:
        return None
    from openjiuwen.agent_teams.paths import global_skills_dir
    from openjiuwen.agent_teams.rails.team_skill_use_rail import create_team_skill_use_rail

    skills_dir = [str(path) for path in inp.skills_dir] or [str(global_skills_dir())]
    return create_team_skill_use_rail(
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


def observability_rail_specs() -> list[RailSpec]:
    """Return the observability rail pair every team-built agent mounts.

    ``core.observability`` owns the agent span itself (harness-level,
    team-agnostic) and ``core.team.observability`` layers the team identity
    onto it, so the two are always mounted together. Each provider checks
    ``is_initialized()`` and is a no-op when tracing is off.

    Returns:
        A fresh list of the two rail specs, safe for the caller to extend.
    """
    return [
        RailSpec(type=TEAM_OBSERVABILITY),
        RailSpec(type=OBSERVABILITY),
    ]


__all__ = [
    "TEAM_TOOL",
    "TEAM_POLICY",
    "TEAM_WORKSPACE",
    "TEAM_TOOL_APPROVAL",
    "TEAM_PLAN_MODE",
    "TEAM_GOAL",
    "TEAM_RELIABILITY",
    "TEAM_SKILL_USE",
    "TEAM_OBSERVABILITY",
    "OBSERVABILITY",
    "observability_dependency_installed",
    "observability_rail_specs",
]
