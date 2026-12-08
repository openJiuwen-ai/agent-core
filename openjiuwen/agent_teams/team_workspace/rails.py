# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.


"""Team workspace rail for transparent version control and locking.

Intercepts standard filesystem tool calls targeting the team workspace
and applies workspace policies (lock checking, auto-commit, push) without
the agent needing special workspace APIs.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from openjiuwen.agent_teams.team_workspace.models import (
    ConflictStrategy,
    WorkspaceMode,
)
from openjiuwen.core.common.logging import team_logger
from openjiuwen.core.foundation.llm.schema.message import ToolMessage
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, mark_tool_skipped, tool_call_skipped
from openjiuwen.harness.rails.base import DeepAgentRail
from openjiuwen.harness.tools.base_tool import ToolOutput

if TYPE_CHECKING:
    from openjiuwen.agent_teams.team_workspace.manager import TeamWorkspaceManager


class TeamWorkspaceRail(DeepAgentRail):
    """Transparent version control and locking for team shared space.

    Intercepts standard filesystem tool calls. When the target is inside
    the shared workspace, applies workspace policies
    (lock checking, auto-commit, push) without the agent needing to know.

    Agent uses standard read_file/write_file — this rail adds behavior.
    """

    WRITE_TOOLS = frozenset({"write_file", "edit_file"})
    DIRECTORY_READ_TOOLS = frozenset({"glob", "grep", "list_files"})

    def __init__(self, workspace_manager: TeamWorkspaceManager, member_name: str):
        super().__init__()
        self._ws = workspace_manager
        self._member_name = member_name
        self._last_pull_time: float = 0.0
        self._pull_interval: float = 5.0

    def init(self, agent) -> None:
        """Populate team_workspace on the agent's CwdState.

        Runs inside the owning agent's asyncio Task context (invoked
        from ``DeepAgent._ensure_initialized`` after ``init_cwd``), so
        the ContextVar-based CwdState created there is the one we
        mutate here.  Future tool calls in this agent can read the
        team workspace root via ``get_team_workspace()``.
        """
        from openjiuwen.core.sys_operation.cwd import set_team_workspace

        set_team_workspace(self._ws.workspace_path)

    async def before_tool_call(self, ctx: AgentCallbackContext) -> None:
        """Resolve shared file arguments, pull updates and check write locks."""
        if tool_call_skipped(ctx):
            return
        tool_name = ctx.inputs.tool_name
        if tool_name in self.DIRECTORY_READ_TOOLS:
            path_key = "path"
        elif tool_name == "read_file" or tool_name in self.WRITE_TOOLS:
            path_key = "file_path"
        else:
            return

        tool_args = self._tool_arguments(ctx.inputs.tool_args)
        raw_path = tool_args.get(path_key)
        target = self._ws.resolve_target(raw_path)
        if target is None:
            return
        absolute_path, relative_path = target
        if not Path(raw_path).is_absolute():
            tool_args[path_key] = absolute_path
            if isinstance(ctx.inputs.tool_args, str):
                serialized = json.dumps(tool_args, ensure_ascii=False)
                ctx.inputs.tool_args = serialized
                if ctx.inputs.tool_call is not None:
                    ctx.inputs.tool_call.arguments = serialized

        await self._maybe_pull()

        if tool_name in self.WRITE_TOOLS and self._ws.config.conflict_strategy == ConflictStrategy.LOCK:
            lock = self._ws.get_lock(relative_path)
            if lock and lock.holder_id != self._member_name and not lock.is_expired():
                tool_msg_text = f"File '{relative_path}' is locked by {lock.holder_name} ({lock.holder_id})"
                team_logger.warning(tool_msg_text)
                mark_tool_skipped(ctx, self.__class__.__name__)
                ctx.inputs.tool_result = ToolOutput(success=False, error=tool_msg_text)
                ctx.inputs.tool_msg = ToolMessage(
                    content=tool_msg_text,
                    tool_call_id=getattr(ctx.inputs.tool_call, "id", ""),
                )

    async def after_tool_call(self, ctx: AgentCallbackContext) -> None:
        """After write/edit in the shared workspace: commit and publish an event.

        Args:
            ctx: Agent callback context with tool_call in inputs.
        """
        tool_name = ctx.inputs.tool_name
        if tool_name not in self.WRITE_TOOLS:
            return

        if getattr(ctx.inputs.tool_result, "success", None) is False:
            return
        tool_args = self._tool_arguments(ctx.inputs.tool_args)
        target = self._ws.resolve_target(tool_args.get("file_path"))
        if target is None:
            return
        _, relative_path = target

        # Auto version control (includes push in distributed mode)
        if self._ws.config.version_control:
            await self._ws.auto_commit(relative_path, self._member_name)

        # Publish event via callback
        if self._ws.publish_event:
            from openjiuwen.agent_teams.schema.events import TeamEvent, WorkspaceArtifactEvent

            await self._ws.publish_event(
                TeamEvent.WORKSPACE_ARTIFACT_UPDATED,
                WorkspaceArtifactEvent(
                    team_name=self._ws.team_name,
                    member_name=self._member_name,
                    artifact_path=relative_path,
                ),
            )

    async def _maybe_pull(self) -> None:
        """Throttled pull: at most once per _pull_interval seconds."""
        if self._ws.mode != WorkspaceMode.DISTRIBUTED:
            return
        now = time.monotonic()
        if now - self._last_pull_time < self._pull_interval:
            return
        self._last_pull_time = now
        await self._ws.pull()

    @staticmethod
    def _tool_arguments(arguments: Any) -> dict[str, Any]:
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except ValueError:
                return {}
        return arguments if isinstance(arguments, dict) else {}
