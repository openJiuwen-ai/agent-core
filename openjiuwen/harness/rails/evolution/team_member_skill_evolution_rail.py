# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Passive Skill evolution and read-only experience tools for teammates."""

from typing import Any

from openjiuwen.agent_evolving.prompts.sections.evolution import build_team_member_evolution_protocol_section
from openjiuwen.agent_evolving.tools.skill import ListSkillExperiencesTool, ReadSkillExperiencesTool
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
from openjiuwen.extensions.observability.semconv import AT_TEAM_NAME
from openjiuwen.extensions.observability.span_context import get_root_span
from openjiuwen.harness.rails.evolution.skill_evolution_rail import SkillEvolutionRail


class TeamMemberSkillEvolutionRail(SkillEvolutionRail):
    """Expose experience queries while retaining passive evolution hooks."""

    def _subscribe_trajectory(
        self,
        ctx: AgentCallbackContext,
        *,
        session_id: str,
        trace_id: str | None,
    ) -> object:
        root = get_root_span(session_id=session_id)
        attributes = getattr(root, "attributes", None) or {}
        if attributes.get(AT_TEAM_NAME):
            from openjiuwen.harness.observability.rail import AgentObservabilityRail

            # The scheduler runs in a separate context from the invoke that
            # subscribed. Use the Team trace and filter before buffering spans.
            member_name = AgentObservabilityRail.resolve_agent_name(ctx.agent)
            if member_name:
                return self._trajectory_span_processor.subscribe(
                    include_span_categories=self._subscription_categories(),
                    trace_id=f"{root.context.trace_id:032x}",
                    member_name=member_name,
                )
        return super()._subscribe_trajectory(ctx, session_id=session_id, trace_id=trace_id)

    def _register_evolution_tools(self, agent: Any) -> list[Any]:
        agent_id = getattr(getattr(agent, "card", None), "id", None)
        query_service = self.experience_manager.experience_query_service
        tools = [
            tool_type(query_service=query_service, language=self._language, agent_id=agent_id)
            for tool_type in (ListSkillExperiencesTool, ReadSkillExperiencesTool)
        ]
        self._register_runtime_tools(agent, tools)
        return tools

    def _register_evolution_review_agent(self, agent: Any) -> None:
        # This rail owns no review agent.
        pass

    @staticmethod
    def _unregister_evolution_review_agent(agent: Any) -> None:
        pass

    async def before_model_call(self, ctx: AgentCallbackContext) -> None:
        builder = getattr(getattr(ctx, "inputs", None), "system_prompt_builder", None)
        if builder is None:
            builder = getattr(ctx.agent, "system_prompt_builder", None)
        if builder is not None:
            builder.add_section(build_team_member_evolution_protocol_section())
