# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.


"""Workspace metadata tool for lock management and version history.

File I/O goes through standard read_file/write_file/glob against the shared
workspace. This tool ONLY handles lock management and version history
queries that have no filesystem equivalent.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict

from openjiuwen.agent_teams.tools.locales import Translator
from openjiuwen.agent_teams.tools.team_tools import TeamTool
from openjiuwen.core.foundation.tool.base import ToolCard
from openjiuwen.harness.tools.base_tool import ToolOutput

if TYPE_CHECKING:
    from openjiuwen.agent_teams.team_workspace.manager import TeamWorkspaceManager


class WorkspaceMetaTool(TeamTool):
    """Workspace metadata operations (lock management and version history).

    File I/O goes through standard read_file/write_file/glob against the shared
    workspace. This tool ONLY handles lock management and version history
    queries that have no filesystem equivalent.
    """

    def __init__(self, workspace: TeamWorkspaceManager, t: Translator):
        super().__init__(
            ToolCard(
                id="team.workspace_meta",
                name="workspace_meta",
                description=t("workspace_meta"),
            )
        )
        self._ws = workspace
        self.card.input_params = {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["lock", "unlock", "locks", "history"],
                    "description": t("workspace_meta", "action"),
                },
                "path": {
                    "type": "string",
                    "description": t("workspace_meta", "path"),
                },
            },
            "required": ["action"],
        }

    async def invoke(self, inputs: Dict[str, Any], **kwargs: Any) -> ToolOutput:
        """Execute a workspace metadata action.

        Args:
            inputs: Tool inputs with required "action" and optional "path".
            **kwargs: May contain "member_name" and "display_name" from caller context.

        Returns:
            ToolOutput with action-specific result data.
        """
        action = inputs.get("action")
        path = inputs.get("path", "")
        member_name = kwargs.get("member_name", "unknown")
        display_name = kwargs.get("display_name", member_name)

        if action in ("lock", "unlock", "history"):
            if not path:
                return ToolOutput(success=False, error=f"'path' is required for {action} action")
            target = self._ws.resolve_target(path, allow_relative=True)
            if target is None:
                return ToolOutput(success=False, error="'path' must resolve inside the team workspace")
            _, path = target

        if action == "lock":
            acquired = await self._ws.acquire_lock(path, member_name, display_name)
            if not acquired:
                lock = self._ws.get_lock(path)
                return ToolOutput(
                    success=False,
                    error=f"Locked by {lock.holder_name}" if lock else "Lock failed",
                )
            return ToolOutput(success=True, data={"locked": path})

        if action == "unlock":
            released = await self._ws.release_lock(path, member_name)
            return ToolOutput(success=True, data={"released": released})

        if action == "locks":
            locks = await self._ws.list_locks()
            return ToolOutput(
                success=True,
                data={"locks": [lock.model_dump() for lock in locks]},
            )

        if action == "history":
            history = await self._ws.get_history(path)
            return ToolOutput(success=True, data={"history": history})

        return ToolOutput(success=False, error=f"Unknown action '{action}'")
