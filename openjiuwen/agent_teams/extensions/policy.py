# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Build native dev-stable team sections without changing disclosure or identity rules."""

from openjiuwen.agent_teams.extensions.ops import bind_policy_loader_scope
from openjiuwen.agent_teams.extensions.models import TeamPolicyBuildInput, TeamPolicyContext
from openjiuwen.agent_teams.prompts import build_team_static_sections
from openjiuwen.agent_teams.prompts.loader import TemplateLoader, load_template
from openjiuwen.core.single_agent.prompts.builder import PromptSection


def build_default_policy_sections(
    build_input: TeamPolicyBuildInput,
    context: TeamPolicyContext,
    *,
    loader: TemplateLoader = load_template,
) -> tuple[PromptSection, ...]:
    """Use this branch's installed templates and its existing native/external split."""
    with bind_policy_loader_scope(loader):
        return tuple(build_team_static_sections(
            role=build_input.role,
            member_name=build_input.member_name,
            lifecycle=context.lifecycle,
            teammate_mode=context.teammate_mode,
            team_mode=context.team_mode,
            dispatch_mode=context.dispatch_mode,
            base_prompt=context.base_prompt,
            language=context.language,
            hitt_enabled=context.hitt_enabled,
            expose_human_agents_to_teammates=context.expose_human_agents_to_teammates,
            workspace_prompt_variant=build_input.workspace_prompt_variant,
        ))
