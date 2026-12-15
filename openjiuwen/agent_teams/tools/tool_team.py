# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Team lifecycle tools: build_team and clean_team."""

from typing import Any

from openjiuwen.agent_teams.prompts.verifier_recipe import build_verifier_spawn_recipe
from openjiuwen.agent_teams.schema.topology import (
    VALID_TOPOLOGIES,
    normalize_topology,
    topology_needs_verifier,
)
from openjiuwen.agent_teams.tools.locales import Translator
from openjiuwen.agent_teams.tools.team import CapabilityOverrides, TeamBackend
from openjiuwen.agent_teams.tools.tool_base import TeamTool
from openjiuwen.core.common.logging import team_logger
from openjiuwen.core.foundation.tool.base import ToolCard
from openjiuwen.harness.tools.base_tool import ToolOutput


# ========== Team Management ==========


class BuildTeamTool(TeamTool):
    """Create a new team"""

    def __init__(
        self,
        team: TeamBackend,
        t: Translator,
        *,
        desc_key: str = "build_team",
        language: str = "cn",
    ):
        super().__init__(
            ToolCard(
                id="team.build_team",
                name="build_team",
                description=t(desc_key),
            )
        )
        self.team = team
        self.db = team.db
        self.messager = team.messager
        self._language = "en" if str(language).lower().startswith("en") else "cn"
        self.card.input_params = {
            "type": "object",
            "properties": {
                "display_name": {"type": "string", "description": t("build_team", "display_name")},
                "team_desc": {"type": "string", "description": t("build_team", "team_desc")},
                "leader_display_name": {
                    "type": "string",
                    "description": t("build_team", "leader_display_name"),
                },
                "leader_desc": {"type": "string", "description": t("build_team", "leader_desc")},
                "enable_hitt": {
                    "type": "boolean",
                    "description": t("build_team", "enable_hitt"),
                },
                "enable_task_verification": {
                    "type": "boolean",
                    "description": t("build_team", "enable_task_verification"),
                },
                "topology": {
                    "type": "string",
                    "enum": sorted(VALID_TOPOLOGIES),
                    "description": t("build_team", "topology"),
                },
            },
            "required": ["display_name", "team_desc", "leader_display_name", "leader_desc"],
        }

    async def invoke(self, inputs: dict[str, Any], **kwargs) -> ToolOutput:
        display_name = inputs.get("display_name")
        leader_display_name = inputs["leader_display_name"]
        # None when LLM omits a field — backend.build_team inherits the
        # spec ceiling. Explicit values set the runtime instance flag
        # (subject to the spec ceiling check).
        enable_hitt_arg = inputs.get("enable_hitt")
        enable_task_verification_arg = inputs.get("enable_task_verification")
        topology_raw = inputs.get("topology")
        try:
            topology = normalize_topology(topology_raw)
        except ValueError as exc:
            return ToolOutput(success=False, error=str(exc))

        await self.team.build_team(
            display_name=display_name,
            desc=inputs.get("team_desc"),
            leader_display_name=leader_display_name,
            leader_desc=inputs["leader_desc"],
            overrides=CapabilityOverrides(
                enable_hitt=enable_hitt_arg,
                enable_task_verification=enable_task_verification_arg,
                topology=topology,
            ),
        )
        data: dict[str, Any] = {
            "team_name": self.team.team_name,
            "display_name": display_name,
            "leader_member_name": self.team.member_name,
            "leader_display_name": leader_display_name,
            "enable_hitt": self.team.hitt_enabled(),
            "enable_task_verification": self.team.task_verification_enabled(),
            "topology": topology,
        }
        if topology_needs_verifier(topology):
            data["verifier_spawn_recipe"] = build_verifier_spawn_recipe(language=self._language)
        return ToolOutput(success=True, data=data)

    def map_result(self, output: ToolOutput) -> str:
        if not output.success:
            return output.error or "Failed to build team"
        d = output.data or {}
        parts = [
            f"Team created: team_name={d.get('team_name')}",
            f"display_name={d.get('display_name')}",
            f"leader_member_name={d.get('leader_member_name')}",
            f"leader_display_name={d.get('leader_display_name')}",
            f"hitt_enabled={d.get('enable_hitt')}",
            f"task_verification={d.get('enable_task_verification')}",
            f"topology={d.get('topology')}",
        ]
        recipe = d.get("verifier_spawn_recipe")
        if isinstance(recipe, dict) and recipe.get("member_name"):
            parts.append(
                f"verifier_spawn_recipe.member_name={recipe.get('member_name')} "
                f"(spawn this standing verifier before workers; see tool data)"
            )
        return " ".join(parts)


class CleanTeamTool(TeamTool):
    """Clean up a team when all members are shutdown"""

    def __init__(self, team: TeamBackend, t: Translator):
        super().__init__(
            ToolCard(
                id="team.clean_team",
                name="clean_team",
                description=t("clean_team"),
            )
        )
        self.team = team
        self.card.input_params = {"type": "object", "properties": {}, "required": []}

    async def invoke(self, inputs: dict[str, Any], **kwargs) -> ToolOutput:
        try:
            team_name = self.team.team_name
            success = await self.team.clean_team()
            if not success:
                return ToolOutput(
                    success=False,
                    error="Active members remain. Use shutdown_member to close all members first.",
                )
            return ToolOutput(success=True, data={"team_name": team_name})
        except Exception as e:
            team_logger.error(f"clean_team failed: {e}")
            return ToolOutput(success=False, error=f"Internal error: {e}")

    def map_result(self, output: ToolOutput) -> str:
        if not output.success:
            return output.error or "Failed to clean team"
        return f"Team cleaned: team_name={output.data['team_name']}"
