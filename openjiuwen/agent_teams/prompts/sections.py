# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.


"""PromptSection builders for the team policy rail.

Each function produces a single ``PromptSection`` covering one slice of
team-specific content (identity, role, workflow, lifecycle, ...). The
rail composes these sections into the shared ``SystemPromptBuilder``
alongside the harness sections (safety, tools, memory, ...).

Section layout (aligned with ``prompt_design.md``):

  P:11  team_role        — role policy + execution mode (always)
  P:12  team_hitt        — HITT collaboration rules. LEADER + HUMAN_AGENT
                          always get the full roster section (when human
                          members exist). TEAMMATE gets a role-neutral
                          anonymous section by default — no human_agent
                          ``member_name`` listed and no "real humans"
                          label — so peer role is not leaked into other
                          members' prompts. Setting
                          ``TeamAgentSpec.expose_human_agents_to_teammates=
                          True`` switches teammates to the legacy roster
                          section.
  P:13  team_workflow    — leader workflow (LEADER only)
  P:14  team_lifecycle   — team lifecycle policy (LEADER only)
  P:15  team_dispatch    — how tasks reach members: autonomous claim vs
                          scheduled assignment (LEADER + TEAMMATE)
  P:16  team_task_state  — the task state machine, one template per dispatch
                          mode (LEADER only). Autonomous documents no verify
                          gate — that mode has neither the ``reviewer``
                          parameter nor the runtime to drive one.
  P:17  team_extra       — user-supplied base prompt (when set)

Team *state* is not a section at all: the member's own identity (its name,
its workspace and its private working agreement), the team metadata and the
peer roster are all delivered into the member's conversation history as they
appear, rendered by ``prompts/messages.py`` and driven by
``agent_teams/team_context.py``. Every member of a role therefore reads the
same prefix, and the state that can change mid-session has exactly one
channel that can correct it.
"""

from __future__ import annotations

import re
from typing import Literal, Optional

from openjiuwen.agent_teams import constants
from openjiuwen.agent_teams.inbound_render import render_team_policy
from openjiuwen.agent_teams.prompts.loader import TemplateLoader, load_template
from openjiuwen.agent_teams.schema.team import TeamRole
from openjiuwen.core.single_agent.prompts.builder import PromptSection, SystemPromptBuilder

# ---------------------------------------------------------------------------
# Section name constants
# ---------------------------------------------------------------------------


class TeamSectionName:
    """Centralized section names owned by ``TeamPolicyRail``."""

    BOOTSTRAP = "team_bootstrap"
    PREBUILT = "team_prebuilt"
    BOUND_GROUP = "team_bound_group"
    ROLE = "team_role"
    HITT = "team_hitt"
    BRIDGE = "team_bridge"
    WORKFLOW = "team_workflow"
    DISPATCH = "team_dispatch"
    TASK_STATE = "team_task_state"
    LIFECYCLE = "team_lifecycle"
    EXTRA = "team_extra"
    INBOUND_TAGS = "team_inbound_tags"


# Single source of truth for system-prompt section ordering. Section builders
# read this when constructing PromptSections; ``priority`` is a render-side
# ordering constant only — the workspace assembler no longer stamps it into
# A-class md frontmatter, so there is no on-disk copy to drift from.
SECTION_PRIORITY: dict[str, int] = {
    TeamSectionName.ROLE: 11,
    TeamSectionName.BOUND_GROUP: 12,
    TeamSectionName.HITT: 12,
    TeamSectionName.BRIDGE: 12,
    TeamSectionName.WORKFLOW: 13,
    TeamSectionName.LIFECYCLE: 14,
    TeamSectionName.DISPATCH: 15,
    TeamSectionName.EXTRA: 17,
    TeamSectionName.INBOUND_TAGS: 18,
}


# ---------------------------------------------------------------------------
# Bilingual labels
# ---------------------------------------------------------------------------

_LABELS: dict[str, dict[str, str]] = {
    "cn": {
        "role_heading": "# 团队角色",
        "workflow_heading": "# 工作流程",
        "dispatch_heading": "# 任务下发与获取",
        "task_state_heading": "# 任务状态流转",
        "lifecycle_heading": "# 团队生命周期",
        "leader_mode_plan": (
            "团队成员执行模式: plan_mode（成员接到任务后需先通过 submit_plan 提交计划，"
            "由你通过 approve_plan 审批后才能执行）"
        ),
        "leader_mode_build": ("团队成员执行模式: build_mode（成员接到任务后自主执行并直接完成，无需你审批计划）"),
        "teammate_mode_plan": (
            "你的执行模式: plan_mode（接到任务后必须先通过 submit_plan 提交计划，"
            "等待 leader 通过 approve_plan 审批后才能开始执行）"
        ),
        "teammate_mode_build": ("你的执行模式: build_mode（接到任务后可自主执行并直接标记完成，无需 leader 审批计划）"),
    },
    "en": {
        "role_heading": "# Team Role",
        "workflow_heading": "# Workflow",
        "dispatch_heading": "# Task Dispatch",
        "task_state_heading": "# Task State Transitions",
        "lifecycle_heading": "# Team Lifecycle",
        "leader_mode_plan": (
            "Teammate execution mode: plan_mode (once a task reaches a teammate it must submit a plan "
            "with submit_plan and wait for your exact plan_id approval via approve_plan "
            "before executing)"
        ),
        "leader_mode_build": (
            "Teammate execution mode: build_mode (once a task reaches a teammate it executes and "
            "completes it autonomously without plan approval)"
        ),
        "teammate_mode_plan": (
            "Your execution mode: plan_mode (once a task reaches you, submit a plan via submit_plan "
            "and wait for the leader to approve that plan_id via approve_plan before executing)"
        ),
        "teammate_mode_build": (
            "Your execution mode: build_mode (once a task reaches you, execute it "
            "autonomously and mark it completed without leader plan approval)"
        ),
    },
}


def _labels_for(language: str) -> dict[str, str]:
    return _LABELS.get(language, _LABELS["cn"])


# ---------------------------------------------------------------------------
# Section builders
# ---------------------------------------------------------------------------


def build_leader_bootstrap_section(
    *,
    swarmflow_enabled: bool,
    language: str = "cn",
    loader: TemplateLoader = load_template,
    recovered: bool = False,
) -> PromptSection:
    """Build the leader's only system-prompt team section (F_76).

    The leader's system prompt carries no collaboration policy at all — just
    who it is, which mechanism to route to, and the instruction to call
    ``build_team``. Everything else is disclosed in that tool's result, so a
    leader never reads the conventions of a dispatch mode its team does not
    run (see :func:`build_leader_policy_disclosure`).

    The ``collaboration_mechanism`` slot carries the build_team-versus-swarmflow
    decision guide, kept in its own ``leader_swarmflow`` template and filled
    only when the leader actually holds the ``swarmflow`` tool — the same signal
    the tool factory gates that tool on. Without the tool the slot collapses to
    empty and the bootstrap is a bare "form the team first" instruction, so the
    leader never deliberates over a mechanism it has no way to run.

    Args:
        swarmflow_enabled: Whether the leader holds the ``swarmflow`` tool.
        language: Prompt language ('cn' or 'en').
        recovered: The leader continues a session whose history already holds the policy, so
            ``build_team`` would be refused. Uses the variant that says so
            instead of routing the leader into that refusal.

    Returns:
        PromptSection carrying the leader bootstrap body.
    """
    mechanism = ""
    if recovered:
        body = loader("leader_bootstrap_recovered", language).content.strip()
    else:
        if swarmflow_enabled:
            mechanism = "\n" + loader("leader_swarmflow", language).content.strip() + "\n"
        body = loader("leader_bootstrap", language).format({"collaboration_mechanism": mechanism}).content.strip()
    return PromptSection(
        name=TeamSectionName.BOOTSTRAP,
        content={language: f"{body}\n"},
        priority=11,
    )


def build_leader_bound_group_section(
    *,
    group: str,
    language: str = "cn",
    loader: TemplateLoader = load_template,
) -> PromptSection:
    """Build the leader section naming the AgentGroup the team is bound to.

    Added only under scheduled dispatch with a bound group and the expert
    tools wired — the same signal that scopes ``view_experts`` to the group —
    so the prompt that says "look inside this group first" and the tool that
    does it appear together. It names the group only: the members are found
    with ``view_experts`` and spawned on demand, so nothing here reads the
    package and the prefix stays byte-stable.

    Args:
        group: The bound AgentGroup's name.
        language: Prompt language ('cn' or 'en').
        loader: Template loader (the per-team workspace loader, or the
            framework default).

    Returns:
        PromptSection naming the bound group.
    """
    body = loader("leader_bound_group", language).format({"group": group}).content.strip()
    return PromptSection(
        name=TeamSectionName.BOUND_GROUP,
        content={language: f"{body}\n"},
        priority=SECTION_PRIORITY[TeamSectionName.BOUND_GROUP],
    )


def build_leader_prebuilt_section(
    *,
    language: str = "cn",
    loader: TemplateLoader = load_template,
) -> PromptSection:
    """Build the leader's opening section for a framework-built team (F_122).

    The ``team_bootstrap`` counterpart for ``bootstrap_mode="framework"``:
    the team already exists when the leader starts and there is no
    ``build_team`` to call, so the section says only who the leader is, that
    the team is a generic one with no members yet, and that the policy,
    team info and roster arrive with the first input as ``<team-policy>`` /
    ``<team-context>`` blocks. It carries no collaboration-mechanism slot:
    the "build_team versus swarmflow" routing guide names a path that does
    not exist here.

    Args:
        language: Prompt language ('cn' or 'en').
        loader: Template loader (the per-team workspace loader, or the
            framework default).

    Returns:
        PromptSection carrying the prebuilt opening body.
    """
    body = loader("leader_prebuilt", language).content.strip()
    return PromptSection(
        name=TeamSectionName.PREBUILT,
        content={language: f"{body}\n"},
        priority=11,
    )


def build_leader_static_sections(
    *,
    bootstrap_mode: str = "leader",
    swarmflow_enabled: bool = False,
    recovered: bool = False,
    bound_group_name: str | None = None,
    base_prompt: str | None = None,
    language: str = "cn",
    loader: TemplateLoader = load_template,
) -> list[PromptSection]:
    """Build the leader's system-prompt prefix: an opening section plus the caller's own prompt.

    The opening section is ``team_bootstrap`` (route to ``build_team``) or,
    for a framework-built team (F_122), ``team_prebuilt`` (the team exists,
    the policy arrives as a ``<team-policy>`` block). The extra section
    stays here rather than moving into the policy disclosure because it is
    not team policy: it is what the SDK caller told *this* leader to do,
    and it has to be in force before the team exists -- it may well be the
    instruction that decides what team to build.

    One assembly for both kinds of leader: the policy rail of an in-process
    leader and the system prompt of a leader driven by a third-party harness.

    Args:
        bootstrap_mode: Who materializes the team ("leader" / "framework").
        swarmflow_enabled: Whether the leader holds the ``swarmflow`` tool.
        recovered: The leader continues a conversation that already holds the
            policy; picks the bootstrap variant that does not route to
            ``build_team``. Ignored for a framework-built team.
        bound_group_name: The bound AgentGroup's name when the expert tools
            are wired under scheduled dispatch, else ``None``.
        base_prompt: The caller's own instruction for this leader.
        language: Prompt language ('cn' or 'en').
        loader: Template loader (the per-team workspace loader, or the
            framework default).

    Returns:
        The leader's static sections, in mount order.
    """
    if bootstrap_mode == "framework":
        opening = build_leader_prebuilt_section(language=language, loader=loader)
    else:
        opening = build_leader_bootstrap_section(
            swarmflow_enabled=swarmflow_enabled,
            language=language,
            loader=loader,
            recovered=recovered,
        )
    sections = [opening]
    # Scheduled dispatch with a bound AgentGroup (F_125 decision 14): name
    # the group so the leader looks for experts there first -- the same
    # signal that scopes ``view_experts`` to it.
    if bound_group_name is not None:
        sections.append(build_leader_bound_group_section(group=bound_group_name, language=language, loader=loader))
    extra = build_team_extra_section(base_prompt=base_prompt, language=language)
    if extra is not None:
        sections.append(extra)
    return sections


def build_team_role_section(
    *,
    role: TeamRole,
    teammate_mode: str = "build_mode",
    workspace_prompt_variant: Literal["native", "external"] = "native",
    task_verification: bool = True,
    language: str = "cn",
    loader: TemplateLoader = load_template,
) -> PromptSection:
    """Build the role policy + execution mode section.

    The member's own ``member_name`` is deliberately NOT rendered here — it is
    the only per-member value and lives in the ``team_identity`` section, so
    this section stays byte-identical across every member sharing a role.

    HUMAN_AGENT takes its own policy instead of the teammate one: an avatar's
    counterparts and output channels differ from a teammate's on the point that
    matters most. Its controller reads the avatar's plain text output directly,
    while the teammate policy makes ``send_message(to="user")`` the mandatory
    reply channel — handing that contract to an avatar makes it answer its
    controller by messaging ``user``, a different real person. BRIDGE_AGENT
    keeps the teammate policy: it is a full teammate whose content happens to
    come from a remote executor.

    Args:
        role: The role whose policy to load.
        teammate_mode: Execution mode applied to teammates in this team
            (``"plan_mode"`` or ``"build_mode"``). For LEADER, rendered
            as a description of how teammates execute; for TEAMMATE,
            rendered as the member's own execution mode.
        workspace_prompt_variant: Workspace wording variant. Native teammates
            receive the ``.team`` mount instructions; external CLI teammates
            receive path-based shared workspace instructions.
        task_verification: The team's task-verification flag. Fills the
            member policies' verify-gate slots (``{{verify_state}}`` /
            ``{{verify_gate_rule}}`` / ``{{reviewer_duty}}``); off, a member
            reads nothing about reviewers -- the same flag that keeps
            ``verify_task`` out of its tool set. The leader policy has no slot.
        language: Prompt language ('cn' or 'en').

    Returns:
        PromptSection containing role policy text under a single H1
        heading, led by the execution-mode line.
    """
    labels = _labels_for(language)
    if role == TeamRole.LEADER:
        policy_name = "leader_policy"
    elif role == TeamRole.HUMAN_AGENT:
        policy_name = "human_agent_policy"
    elif workspace_prompt_variant == "external":
        policy_name = "teammate_policy_external"
    else:
        policy_name = "teammate_policy"
    template = loader(policy_name, language)
    # Only the member policies carry verify-gate slots; a workspace-evolved or
    # stand-in template without them is used as is.
    if role != TeamRole.LEADER and "{{" in template.content:
        template = template.format(_member_verify_slots(role, task_verification, language, loader))
    role_text = _collapse_blank_runs(template.content)

    # The execution mode describes how a member plans and completes work it
    # took on itself. An avatar never does — it acts only on its controller's
    # instruction — so the mode line says nothing to it.
    # The mode line says what happens *after* a task reaches a member, never
    # how it gets there — claiming (autonomous) vs. being started by the
    # scheduler (scheduled) is the dispatch section's story, and this section
    # is shared by both modes.
    if role == TeamRole.HUMAN_AGENT:
        mode_line = ""
    else:
        is_plan_mode = teammate_mode == "plan_mode"
        if role == TeamRole.LEADER:
            mode_label_key = "leader_mode_plan" if is_plan_mode else "leader_mode_build"
        else:
            mode_label_key = "teammate_mode_plan" if is_plan_mode else "teammate_mode_build"
        mode_line = f"{labels[mode_label_key]}\n\n"
    body = f"{labels['role_heading']}\n\n{mode_line}{role_text}\n"
    return PromptSection(
        name=TeamSectionName.ROLE,
        content={language: body},
        priority=SECTION_PRIORITY[TeamSectionName.ROLE],
    )


_WORKFLOW_TEMPLATES: dict[str, str] = {
    "default": "leader_workflow",
    "predefined": "leader_workflow_predefined",
    "hybrid": "leader_workflow_hybrid",
}


def build_team_workflow_section(
    *,
    role: TeamRole,
    team_mode: str = "default",
    language: str = "cn",
    loader: TemplateLoader = load_template,
) -> Optional[PromptSection]:
    """Build the workflow section (LEADER only).

    Args:
        role: LEADER or TEAMMATE.
        team_mode: Workflow variant — "default", "predefined", or "hybrid".
        language: Prompt language.

    Returns:
        PromptSection wrapping the matching ``leader_workflow_*.md``
        under an H1 heading; ``None`` for non-leader roles.
    """
    if role != TeamRole.LEADER:
        return None
    labels = _labels_for(language)
    template_name = _WORKFLOW_TEMPLATES.get(team_mode, "leader_workflow")
    workflow_text = loader(template_name, language).content.strip()
    body = f"{labels['workflow_heading']}\n\n{workflow_text}\n"
    return PromptSection(
        name=TeamSectionName.WORKFLOW,
        content={language: body},
        priority=SECTION_PRIORITY[TeamSectionName.WORKFLOW],
    )


_DISPATCH_MODES: frozenset[str] = frozenset({"autonomous", "scheduled"})

# Only LEADER and TEAMMATE take part in task dispatch. HUMAN_AGENT already
# carries the "wait for assignment" contract in its HITT section, and
# BRIDGE_AGENT is a relay avatar that owns no board work.
_DISPATCH_ROLE_SLUGS: dict[TeamRole, str] = {
    TeamRole.LEADER: "leader",
    TeamRole.TEAMMATE: "teammate",
    TeamRole.EXTERNAL_CLI: "teammate",
}


def build_team_dispatch_section(
    *,
    role: TeamRole,
    dispatch_mode: str = "autonomous",
    member_messaging: bool = False,
    member_subtasks: bool = False,
    task_verification: bool = True,
    language: str = "cn",
    loader: TemplateLoader = load_template,
) -> Optional[PromptSection]:
    """Build the task-dispatch section (LEADER + TEAMMATE).

    The dispatch mode is orthogonal to ``team_mode``: ``team_mode`` decides
    whether the roster can grow, this decides how a task reaches the member
    who executes it. Keeping them in separate sections avoids a template
    matrix (``3 x 2``) — each dimension contributes its own file.

    Args:
        role: Team role; roles outside ``_DISPATCH_ROLE_SLUGS`` get None.
        dispatch_mode: ``"autonomous"`` (members claim from the board) or
            ``"scheduled"`` (leader assigns, the scheduler starts members).
        member_messaging: Whether scheduled members may message each other
            (``TeamAgentSpec.enable_member_messaging``, F_126). Fills the
            scheduled templates' ``{{member_messaging}}`` capability slot —
            the same signal that picks the member ``send_message`` variant.
            Ignored under autonomous dispatch.
        member_subtasks: Whether scheduled members may split their task into
            subtasks (``TeamAgentSpec.max_subtask_depth > 0``, F_128). Fills the
            scheduled templates' ``{{member_subtasks}}`` capability slot — the
            same signal that grants members ``create_task``; empty when off.
        task_verification: The team's effective task-verification flag
            (``TeamBackend.task_verification_enabled()``, F_62). Fills the
            scheduled leader template's ``{{review_rules}}`` /
            ``{{review_escalation}}`` / ``{{review_guide}}`` slots; when off
            the leader reads nothing about reviewers -- the same flag that
            makes ``create_task`` / ``update_task`` drop them. The scheduled
            teammate template's ``{{review_outcome}}`` slot follows it too.
            Ignored under autonomous dispatch.
        language: Prompt language.

    Returns:
        PromptSection wrapping the matching ``dispatch_<mode>_<role>.md``
        under an H1 heading; ``None`` for roles that own no board work.
    """
    slug = _DISPATCH_ROLE_SLUGS.get(role)
    if slug is None:
        return None
    mode = dispatch_mode if dispatch_mode in _DISPATCH_MODES else "autonomous"
    labels = _labels_for(language)
    template = loader(f"dispatch_{mode}_{slug}", language)
    if mode == "scheduled":
        template = template.format(
            {
                "member_messaging": _scheduled_member_messaging(slug, member_messaging, language, loader),
                # The slot ends a list line in both templates, so the rule
                # joins the list as its own item and an empty slot leaves no
                # blank line behind.
                "member_subtasks": (
                    "\n" + loader(f"dispatch_scheduled_{slug}_subtasks", language).content.strip()
                    if member_subtasks
                    else ""
                ),
            }
        )
        if slug == "teammate":
            # Ends a sentence of the completion step, so the filler brings its
            # own separator (none between CJK sentences).
            review_outcome = ""
            if task_verification:
                separator = "" if language == "cn" else " "
                review_outcome = separator + loader("dispatch_scheduled_teammate_review", language).content.strip()
            template = template.format({"review_outcome": review_outcome})
        if slug == "leader":
            # Inline task members (F_118) sit behind a hard switch; when it is off
            # the passage that teaches `member` / `lifetime` / dormancy goes with it.
            inline_member = ""
            if constants.INLINE_TASK_MEMBER_ENABLED:
                inline_member = loader("dispatch_scheduled_leader_inline_member", language).content.strip() + "\n\n"
            review_slots = _scheduled_review_slots(task_verification, language, loader)
            template = template.format({"inline_member": inline_member, **review_slots})
    dispatch_text = template.content.strip()
    body = f"{labels['dispatch_heading']}\n\n{dispatch_text}\n"
    return PromptSection(
        name=TeamSectionName.DISPATCH,
        content={language: body},
        priority=SECTION_PRIORITY[TeamSectionName.DISPATCH],
    )


_BLANK_RUN_PATTERN = re.compile(r"\n{3,}")


def _collapse_blank_runs(text: str) -> str:
    """Strip a rendered template and fold the blank runs an empty slot leaves."""
    return _BLANK_RUN_PATTERN.sub("\n\n", text).strip()


def _member_verify_slots(role: TeamRole, enabled: bool, language: str, loader: TemplateLoader) -> dict[str, str]:
    """Fill the verify-gate slots of a member role policy.

    The teammate policies carry three (the ``in_review`` state, the verify-gate
    rule that joins the state list, and the reviewer duty paragraph); the
    human-agent policy carries only the reviewer duty, worded for an avatar.
    With verification off every slot is empty.
    """
    if role == TeamRole.HUMAN_AGENT:
        duty = loader("human_agent_reviewer", language).content.strip() if enabled else ""
        return {"reviewer_duty": ("\n" + duty) if duty else ""}
    if not enabled:
        return {"verify_state": "", "verify_gate_rule": "", "reviewer_duty": ""}
    return {
        "verify_state": " / in_review",
        "verify_gate_rule": "\n" + loader("teammate_verify_gate_rule", language).content.strip(),
        "reviewer_duty": loader("teammate_reviewer_duty", language).content.strip(),
    }


def _scheduled_review_slots(enabled: bool, language: str, loader: TemplateLoader) -> dict[str, str]:
    """Fill the scheduled leader template's three verify-gate slots.

    The reviewer rule joins the handoff list as its own item and the
    escalation clause joins the scheduler-input sentence, so both fillers
    carry their own separator; with verification off every slot collapses to
    empty and the leader is told nothing about a gate the tools will drop.
    """
    if not enabled:
        return {"review_rules": "", "review_escalation": "", "review_guide": ""}
    return {
        "review_rules": "\n" + loader("dispatch_scheduled_leader_review_rules", language).content.strip(),
        "review_escalation": loader("dispatch_scheduled_leader_review_escalation", language).content.strip(),
        "review_guide": loader("dispatch_scheduled_leader_review", language).content.strip(),
    }


def _scheduled_member_messaging(slug: str, enabled: bool, language: str, loader: TemplateLoader) -> str:
    """Render the ``{{member_messaging}}`` slot of a scheduled dispatch template.

    The leader always gets a rule (who members can reach decides how it routes
    information). The teammate's closed rule already lives in its
    ``send_message`` description, so its slot collapses to empty there and the
    template keeps the slot on its last line for ``strip()`` to absorb.
    """
    if enabled:
        return loader(f"dispatch_scheduled_{slug}_messaging_open", language).content.strip()
    if slug == "leader":
        return loader("dispatch_scheduled_leader_messaging_closed", language).content.strip()
    return ""


def build_team_task_state_section(
    *,
    role: TeamRole,
    dispatch_mode: str = "autonomous",
    task_verification: bool = True,
    language: str = "cn",
    loader: TemplateLoader = load_template,
) -> Optional[PromptSection]:
    """Build the task state-machine section (LEADER only).

    The state machine is not mode-neutral, so it gets one template per dispatch
    mode rather than one template with mode caveats inside it. Two edges differ
    outright — who drives ``pending -> in_progress``, and whether a verify gate
    exists at all — and a single text describing both had to hedge every line,
    which is how the autonomous leader ended up being told to call
    ``create_task(reviewer=[...])``: a parameter that mode's ``create_task``
    does not have.

    Autonomous therefore documents no verify gate. That is not an omission:
    ``TaskCreateTool`` exposes no ``reviewer``, and the gate cannot be reached
    by hand either — the reviewer machinery is driven by the scheduling runtime,
    which only a scheduled-dispatch leader has, so a task pushed into
    ``in_review`` there would stall with nobody to rule on it.

    Args:
        role: Team role; only LEADER owns the board-level state machine.
        dispatch_mode: ``"autonomous"`` or ``"scheduled"``; unknown values fall
            back to ``"autonomous"``, matching ``build_team_dispatch_section``.
        task_verification: The team's effective task-verification flag. A
            scheduled team with it off has no verify gate either -- reviewers
            are dropped on write -- so it takes ``task_state_scheduled_unreviewed``,
            which, like the autonomous template, has no ``in_review``.
        language: Prompt language.

    Returns:
        PromptSection wrapping the matching ``task_state_<mode>.md`` under an
        H1 heading; ``None`` for non-leader roles.
    """
    if role != TeamRole.LEADER:
        return None
    mode = dispatch_mode if dispatch_mode in _DISPATCH_MODES else "autonomous"
    labels = _labels_for(language)
    template_name = f"task_state_{mode}"
    if mode == "scheduled" and not task_verification:
        template_name = "task_state_scheduled_unreviewed"
    state_text = loader(template_name, language).content.strip()
    body = f"{labels['task_state_heading']}\n\n{state_text}\n"
    return PromptSection(
        name=TeamSectionName.TASK_STATE,
        content={language: body},
        priority=16,
    )


def build_team_lifecycle_section(
    *,
    role: TeamRole,
    lifecycle: str,
    language: str = "cn",
    loader: TemplateLoader = load_template,
) -> Optional[PromptSection]:
    """Build the team lifecycle section (LEADER only).

    Args:
        role: LEADER or TEAMMATE.
        lifecycle: ``"persistent"`` or ``"temporary"``.
        language: Prompt language.

    Returns:
        PromptSection containing the lifecycle template; ``None`` for
        non-leader roles.
    """
    if role != TeamRole.LEADER:
        return None
    labels = _labels_for(language)
    template_name = "lifecycle_persistent" if lifecycle == "persistent" else "lifecycle_temporary"
    lifecycle_text = loader(template_name, language).content.strip()
    body = f"{labels['lifecycle_heading']}\n\n{lifecycle_text}\n"
    return PromptSection(
        name=TeamSectionName.LIFECYCLE,
        content={language: body},
        priority=SECTION_PRIORITY[TeamSectionName.LIFECYCLE],
    )


def build_team_extra_section(
    *,
    base_prompt: str | None,
    language: str = "cn",
) -> Optional[PromptSection]:
    """Build the user-supplied extra instructions section.

    No header is added so the user's text reads like a continuation of
    the policy stack.

    Returns:
        PromptSection with the base prompt body, or ``None`` when empty.
    """
    if not base_prompt or not base_prompt.strip():
        return None
    return PromptSection(
        name=TeamSectionName.EXTRA,
        content={language: f"{base_prompt.strip()}\n"},
        priority=SECTION_PRIORITY[TeamSectionName.EXTRA],
    )


def build_team_inbound_tags_section(
    *,
    language: str = "cn",
    loader: TemplateLoader = load_template,
) -> PromptSection:
    """Build the static notice explaining inbound message XML tags (§5.2).

    Explains the ``<team-inbound>`` / ``<team-note>`` / ``<team-event>`` tag
    system and the ``for="controller"`` marker, so the LLM reads inbound
    messages and framework events with clear boundaries. The bilingual body
    lives in ``<lang>/inbound_tags.md``.

    Args:
        language: Prompt language ('cn' or 'en').

    Returns:
        PromptSection with the bilingual inbound-tags body.
    """
    del language  # content carries both languages; selection happens at render
    content = {
        "cn": loader("inbound_tags", "cn").content,
        "en": loader("inbound_tags", "en").content,
    }
    return PromptSection(
        name=TeamSectionName.INBOUND_TAGS,
        content=content,
        priority=SECTION_PRIORITY[TeamSectionName.INBOUND_TAGS],
    )


def _self_member_line(self_name: str | None, language: str) -> str:
    """Render the 'your member_name is X' line, or empty when unset."""
    if not self_name:
        return ""
    if language == "cn":
        return f"你的 member_name 是 `{self_name}`。\n"
    return f"Your member_name is `{self_name}`.\n"


def _hitt_template_name(role: TeamRole, expose_human_agents_to_teammates: bool) -> str | None:
    """Pick the HITT contract template for a role.

    TEAMMATE defaults to the role-neutral anonymous template; the
    ``expose_human_agents_to_teammates`` flag switches it to the roster-aware
    variant. Returns ``None`` for roles without a HITT section.
    """
    if role == TeamRole.LEADER:
        return "hitt_leader"
    if role == TeamRole.TEAMMATE or role == TeamRole.EXTERNAL_CLI:
        return "hitt_teammate" if expose_human_agents_to_teammates else "hitt_teammate_anonymous"
    if role == TeamRole.HUMAN_AGENT:
        return "hitt_human_agent"
    return None


def _hitt_contract_body(
    role: TeamRole,
    self_member_name: str | None,
    expose_human_agents_to_teammates: bool,
    language: str,
    loader: TemplateLoader = load_template,
) -> str | None:
    """Render the HITT collaboration-contract markdown (rules only).

    The human roster is NOT inlined here — human members appear in the unified
    ``team_members`` roster tagged ``[human]`` (gated by
    ``expose_human_agents_to_teammates``). Only the human-agent contract carries
    a ``{{self_line}}`` placeholder (the avatar's own member_name); the leader /
    teammate templates are plain text and skip the format step.
    """
    template_name = _hitt_template_name(role, expose_human_agents_to_teammates)
    if template_name is None:
        return None
    template = loader(template_name, language)
    if role == TeamRole.HUMAN_AGENT:
        self_line = _self_member_line(self_member_name, language)
        return template.format({"self_line": self_line}).content
    return template.content


def build_team_hitt_section(
    *,
    role: TeamRole,
    hitt_enabled: bool = False,
    language: str = "cn",
    self_member_name: str | None = None,
    expose_human_agents_to_teammates: bool = False,
    loader: TemplateLoader = load_template,
) -> Optional[PromptSection]:
    """Build the HITT collaboration-contract section (rules only).

    Present only when HITT is enabled for the team (``hitt_enabled``). The rules
    reference the ``[human]``-tagged entries in the unified ``team_members``
    roster rather than an inline human roster, so the section is static
    (byte-stable in the system-prompt prefix) — gated on the HITT capability
    flag rather than the live roster, so the rules are ready even before any
    human agent is spawned. Text is role-specific: LEADER gets assignment
    rules, TEAMMATE gets role-neutral collaboration habits (anonymous by
    default; ``expose_human_agents_to_teammates`` switches to the roster-aware
    variant), HUMAN_AGENT gets the avatar self-contract.

    Args:
        role: The role whose prompt this section targets.
        hitt_enabled: Whether HITT is enabled for the team. False → no section.
        language: "cn" or "en".
        self_member_name: The current member's own name, injected into the
            human-agent contract so the avatar knows which entry is itself.
        expose_human_agents_to_teammates: TEAMMATE-only switch between the
            anonymous (default) and roster-aware contract templates.

    Returns:
        The contract PromptSection, or ``None``.
    """
    if not hitt_enabled:
        return None
    body = _hitt_contract_body(role, self_member_name, expose_human_agents_to_teammates, language, loader=loader)
    if body is None:
        return None
    return PromptSection(
        name=TeamSectionName.HITT,
        content={language: body},
        priority=SECTION_PRIORITY[TeamSectionName.HITT],
    )


def build_team_bridge_section(
    *,
    role: TeamRole,
    language: str = "cn",
    self_member_name: str | None = None,
    loader: TemplateLoader = load_template,
) -> Optional[PromptSection]:
    """Build the Bridge Agent self-contract section (BRIDGE_AGENT only).

    Bridge members are ordinary teammates from every other member's point of
    view — they appear untagged in the unified ``team_members`` roster and get
    no peer-facing section. Only the bridge avatar itself receives this
    scheduling self-contract (how to relay the remote executor's output). The
    ``{{self_line}}`` placeholder carries the avatar's own member_name.

    Args:
        role: The role whose prompt this section targets. Non-BRIDGE_AGENT
            roles get no section.
        language: ``"cn"`` or ``"en"``.
        self_member_name: The bridge avatar's own name.

    Returns:
        The bridge self-contract PromptSection, or ``None``.
    """
    if role != TeamRole.BRIDGE_AGENT:
        return None
    self_line = _self_member_line(self_member_name, language)
    body = loader("bridge_agent", language).format({"self_line": self_line}).content
    return PromptSection(
        name=TeamSectionName.BRIDGE,
        content={language: body},
        priority=SECTION_PRIORITY[TeamSectionName.BRIDGE],
    )


def build_team_static_sections(
    *,
    role: TeamRole,
    member_name: str | None,
    lifecycle: str = "temporary",
    teammate_mode: str = "build_mode",
    team_mode: str = "default",
    dispatch_mode: str = "autonomous",
    member_messaging: bool = False,
    member_subtasks: bool = False,
    base_prompt: str | None = None,
    language: str = "cn",
    hitt_enabled: bool = False,
    expose_human_agents_to_teammates: bool = False,
    workspace_prompt_variant: Literal["native", "external"] = "native",
    task_verification: bool = True,
    loader: TemplateLoader = load_template,
) -> list[PromptSection]:
    """Build the never-changing team sections for one member.

    Single source of truth for the static team sections. In-process DeepAgent
    members call this through :class:`TeamPolicyRail`; external CLI members call
    it directly to build a standalone prompt snapshot. Every section here is
    static — HITT is gated on ``hitt_enabled``, bridge on ``role ==
    BRIDGE_AGENT``. Team state is NOT built here: the member's own identity,
    the team metadata and the peer roster are all delivered into the member's
    conversation as they appear (see ``agent_teams/team_context.py``), which
    keeps this prefix identical for every member of a role and leaves one
    correctable channel for the state that can change mid-session.

    Args:
        role: LEADER or TEAMMATE (other roles get the role-appropriate slices).
        member_name: Semantic member identifier, which feeds the HITT / bridge
            self-contracts.
        lifecycle: Team lifecycle ("temporary" / "persistent").
        teammate_mode: Teammate execution mode ("build_mode" / "plan_mode").
        team_mode: Team mode ("default" / "predefined" / "hybrid").
        dispatch_mode: How tasks reach members ("autonomous" / "scheduled").
        member_messaging: Whether scheduled members may message each other
            (F_126); forwarded to the dispatch section.
        member_subtasks: Whether scheduled members may split their task into
            subtasks (F_128); forwarded to the dispatch section.
        base_prompt: Optional user-supplied prompt appended as the extra section.
        language: Prompt language ("cn" / "en").
        hitt_enabled: Whether HITT is enabled for the team; gates the static
            HITT collaboration contract.
        expose_human_agents_to_teammates: Whether teammates get the roster-aware
            HITT variant (and, via the caller, the ``[human]`` roster tag).
        workspace_prompt_variant: Workspace wording variant forwarded to the
            teammate role policy section.
        task_verification: The team's effective task-verification flag;
            forwarded to the role, dispatch and task-state sections.

    Returns:
        The non-None sections, unsorted (the caller orders by priority).
    """
    builders = [
        build_team_role_section(
            role=role,
            teammate_mode=teammate_mode,
            workspace_prompt_variant=workspace_prompt_variant,
            task_verification=task_verification,
            language=language,
            loader=loader,
        ),
        build_team_hitt_section(
            role=role,
            hitt_enabled=hitt_enabled,
            language=language,
            self_member_name=member_name,
            expose_human_agents_to_teammates=expose_human_agents_to_teammates,
            loader=loader,
        ),
        build_team_bridge_section(
            role=role,
            language=language,
            self_member_name=member_name,
            loader=loader,
        ),
        build_team_workflow_section(
            role=role,
            team_mode=team_mode,
            language=language,
            loader=loader,
        ),
        build_team_dispatch_section(
            role=role,
            dispatch_mode=dispatch_mode,
            member_messaging=member_messaging,
            member_subtasks=member_subtasks,
            task_verification=task_verification,
            language=language,
            loader=loader,
        ),
        build_team_task_state_section(
            role=role,
            dispatch_mode=dispatch_mode,
            task_verification=task_verification,
            language=language,
            loader=loader,
        ),
        build_team_lifecycle_section(
            role=role,
            lifecycle=lifecycle,
            language=language,
            loader=loader,
        ),
        build_team_extra_section(
            base_prompt=base_prompt,
            language=language,
        ),
    ]
    sections = [section for section in builders if section is not None]
    # Every team member — in-process or external CLI — receives inbound
    # messages, framework events and team-state updates as <team-inbound> /
    # <team-event> / <team-context> XML, so the inbound tag notice is always
    # included.
    sections.append(build_team_inbound_tags_section(language=language, loader=loader))
    return sections


def build_leader_policy_disclosure(
    *,
    lifecycle: str = "temporary",
    teammate_mode: str = "build_mode",
    team_mode: str = "default",
    dispatch_mode: str = "autonomous",
    member_messaging: bool = False,
    member_subtasks: bool = False,
    language: str = "cn",
    hitt_enabled: bool = False,
    task_verification: bool = True,
    loader: TemplateLoader = load_template,
) -> str:
    """Render the leader's collaboration policy for the ``build_team`` result.

    This is the disclosure half of the leader's progressive-disclosure split
    (F_76): the same sections that used to sit in the leader's system prompt,
    assembled the same way (priority-ordered, ``\\n\\n``-joined), but delivered
    as the ``build_team`` tool result instead. Which variant of each section
    the leader reads is decided by the arguments of the very call that created
    the team, so the conventions of a dispatch mode the team does not run never
    reach it.

    Excluded on purpose:

    * ``team_identity`` — per-member, delivered through the conversation by
      ``TeamContextTracker``.
    * ``team_extra`` — the user-supplied base prompt is the caller's own
      instruction to this leader, not team policy, and has to be in force
      *before* the team exists. It stays in the system prompt.
    * ``team_bootstrap`` — already in the system prompt; repeating the routing
      guide after the route has been taken is noise.

    Args:
        lifecycle: Team lifecycle ("temporary" / "persistent").
        teammate_mode: Teammate execution mode ("build_mode" / "plan_mode").
        team_mode: Team mode ("default" / "predefined" / "hybrid").
        dispatch_mode: How tasks reach members ("autonomous" / "scheduled").
        member_messaging: Whether scheduled members may message each other
            (F_126); decides which messaging rule the leader reads.
        member_subtasks: Whether scheduled members may split their task into
            subtasks (F_128); adds the leader's subtask rule.
        language: Prompt language ("cn" / "en").
        hitt_enabled: The team's effective HITT flag, as resolved by this
            ``build_team`` call — not the spec ceiling.
        task_verification: The team's effective task-verification flag, as
            ``TeamBackend.task_verification_enabled()`` reports it once the
            team exists; off drops every reviewer passage.

    Returns:
        The rendered policy text, or ``""`` when no section produced content.
    """
    sections = build_team_static_sections(
        role=TeamRole.LEADER,
        member_name=None,
        lifecycle=lifecycle,
        teammate_mode=teammate_mode,
        team_mode=team_mode,
        dispatch_mode=dispatch_mode,
        member_messaging=member_messaging,
        member_subtasks=member_subtasks,
        base_prompt=None,
        language=language,
        hitt_enabled=hitt_enabled,
        task_verification=task_verification,
        loader=loader,
    )
    builder = SystemPromptBuilder(language=language)
    for section in sections:
        builder.add_section(section)
    return builder.build()


def build_team_member_system_prompt(
    *,
    role: TeamRole,
    member_name: str | None,
    lifecycle: str = "temporary",
    teammate_mode: str = "build_mode",
    team_mode: str = "default",
    dispatch_mode: str = "autonomous",
    member_messaging: bool = False,
    member_subtasks: bool = False,
    base_prompt: str | None = None,
    language: str = "cn",
    hitt_enabled: bool = False,
    expose_human_agents_to_teammates: bool = False,
    workspace_prompt_variant: Literal["native", "external"] = "native",
    mcp_server_name: str | None = None,
    loader: TemplateLoader = load_template,
    sections: tuple[PromptSection, ...] | None = None,
    task_verification: bool = True,
) -> str:
    """Render a member's team sections into a single standalone system prompt.

    Used to give an external CLI member (whose brain is not a local DeepAgent)
    the same team-rail sections an in-process member gets, assembled the same
    way (priority-ordered, ``\\n\\n``-joined). It includes ONLY the team
    sections — the harness / other DeepAgent rails do not apply to an external
    CLI, so their prompt contributions are intentionally excluded.

    What the prompt carries is the team's standing policy: the role and the
    collaboration contracts every member of that role shares. Who this member
    is -- its name, its workspace and its private working agreement -- is team
    state, so it reaches the member the same way the team metadata and the peer
    roster do: as a ``<team-context>`` message in its conversation (see
    ``agent_teams/team_context.py``). Stating it in both places said the same
    thing twice, and the identity restated in a system prompt could never be
    corrected when the member's private agreement was evolved mid-session.

    A member whose tools arrive through MCP does not see them under the bare
    names this policy uses: its CLI puts every MCP tool in a namespace of its
    own, and a CLI that ships tools of its own may well have one whose name
    resembles a team tool's. Passing ``mcp_server_name`` wraps the prompt in
    ``<team-policy>`` and declares, once, that the bare names belong to that
    server. Only the server name is stated -- how the CLI spells out one of its
    tools is the harness provider's to declare, next to the tools it registered.

    Args:
        mcp_server_name: The MCP server providing the team's tools, when the
            member reaches them through MCP. ``None`` (an in-process member,
            which calls its tools by the bare name) renders the policy alone.
        sections: Pre-built sections to render instead of assembling the
            default set here. The extension-wired external-CLI path passes
            the ``team.build_policy`` chain output this way, so handler
            rewrites reach the CLI member's prompt; ``None`` (the default)
            builds the default set from the remaining args.

    Other args mirror :func:`build_team_static_sections`.

    Returns:
        The rendered system prompt, or ``""`` when no section produced content.
    """
    if sections is not None:
        return _render_extension_sections(
            sections,
            language=language,
            mcp_server_name=mcp_server_name,
            loader=loader,
        )
    sections = build_team_static_sections(
        role=role,
        member_name=member_name,
        lifecycle=lifecycle,
        teammate_mode=teammate_mode,
        team_mode=team_mode,
        dispatch_mode=dispatch_mode,
        member_messaging=member_messaging,
        member_subtasks=member_subtasks,
        base_prompt=base_prompt,
        language=language,
        hitt_enabled=hitt_enabled,
        expose_human_agents_to_teammates=expose_human_agents_to_teammates,
        workspace_prompt_variant=workspace_prompt_variant,
        task_verification=task_verification,
        loader=loader,
    )
    return _render_standalone_prompt(sections, language=language, mcp_server_name=mcp_server_name, loader=loader)


def build_leader_system_prompt(
    *,
    bootstrap_mode: str = "leader",
    swarmflow_enabled: bool = False,
    recovered: bool = False,
    bound_group_name: str | None = None,
    base_prompt: str | None = None,
    language: str = "cn",
    mcp_server_name: str | None = None,
    loader: TemplateLoader = load_template,
) -> str:
    """Render the leader's team sections into a single standalone system prompt.

    The leader counterpart of :func:`build_team_member_system_prompt`, for a
    leader whose brain is a third-party harness. It carries the same prefix an
    in-process leader gets from its policy rail (see
    :func:`build_leader_static_sections`); the rest of the collaboration
    policy reaches it the same way too -- in the ``build_team`` result, or as
    a ``<team-policy>`` block for a framework-built team.

    Args:
        mcp_server_name: The MCP server providing the team's tools, when the
            leader reaches them through MCP; ``None`` renders the policy alone.

    Other args mirror :func:`build_leader_static_sections`.

    Returns:
        The rendered system prompt.
    """
    sections = build_leader_static_sections(
        bootstrap_mode=bootstrap_mode,
        swarmflow_enabled=swarmflow_enabled,
        recovered=recovered,
        bound_group_name=bound_group_name,
        base_prompt=base_prompt,
        language=language,
        loader=loader,
    )
    return _render_standalone_prompt(sections, language=language, mcp_server_name=mcp_server_name, loader=loader)


def _render_standalone_prompt(
    sections: list[PromptSection],
    *,
    language: str,
    mcp_server_name: str | None,
    loader: TemplateLoader,
) -> str:
    """Join team sections into one prompt, declaring the tool namespace when there is one."""
    builder = SystemPromptBuilder(language=language)
    for section in sections:
        builder.add_section(section)
    prompt = builder.build()
    if not prompt or not mcp_server_name:
        return prompt
    note = loader("tool_namespace", language).format({"server": mcp_server_name}).content.strip()
    return render_team_policy(body=prompt, tools=mcp_server_name, note=note)


def _render_extension_sections(
    sections: tuple[PromptSection, ...],
    *,
    language: str,
    mcp_server_name: str | None,
    loader: TemplateLoader,
) -> str:
    """Render an extension result without running the default section builders."""
    builder = SystemPromptBuilder(language=language)
    for section in sections:
        builder.add_section(section)
    prompt = builder.build()
    if not prompt or not mcp_server_name:
        return prompt
    note = loader("tool_namespace", language).format({"server": mcp_server_name}).content.strip()
    return render_team_policy(body=prompt, tools=mcp_server_name, note=note)


__all__ = [
    "TeamSectionName",
    "build_leader_bootstrap_section",
    "build_leader_bound_group_section",
    "build_leader_policy_disclosure",
    "build_leader_prebuilt_section",
    "build_leader_static_sections",
    "build_leader_system_prompt",
    "build_team_bridge_section",
    "build_team_dispatch_section",
    "build_team_extra_section",
    "build_team_hitt_section",
    "build_team_inbound_tags_section",
    "build_team_lifecycle_section",
    "build_team_member_system_prompt",
    "build_team_role_section",
    "build_team_static_sections",
    "build_team_task_state_section",
    "build_team_workflow_section",
]
