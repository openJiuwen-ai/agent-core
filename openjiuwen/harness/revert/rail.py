# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""RevertRail: the DeepAgent side of tool revert.

Hooks and where they run (see ``rails/AGENTS.md`` for the routing):

- ``BEFORE_INVOKE`` (outer DeepAgent): hold the workspace for the session, number
  the round, start the session's first workspace scan. A failure stops the round
  (``AbortError``).
- ``ON_USER_MESSAGE`` (inner ReAct): give the model the notes of reverts done since
  the last round, in the context ReAct loaded for this round, just before the
  round's input. A note leaves the queue once it is saved there; a failure stops the
  round (``AbortError``) and the note stays queued.
- ``AFTER_MODEL_CALL`` (inner ReAct): run the tools the model was just given that may
  change something one at a time, such as an MCP server's tools listed for the first time.
- ``BEFORE_TOOL_CALL`` (inner ReAct): scan and record the intent of a call that may
  change something. Runs last, after permission and interrupt rails decided
  whether the call runs.
- ``AFTER_TOOL_CALL`` / ``ON_TOOL_EXCEPTION`` (inner ReAct): scan again and record
  what the call changed. Runs first, before other rails rewrite the result.
- ``AFTER_INVOKE`` (outer DeepAgent): publish the round's revert list.

The workspace and sys_operation are injected before ``init``. A sandboxed
sys_operation means the workspace is not on this machine, so its files are not
scanned.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import BaseError, build_error
from openjiuwen.core.runner.callback.errors import AbortError
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, AgentCallbackEvent
from openjiuwen.core.sys_operation.base import OperationMode
from openjiuwen.harness.rails.base import DeepAgentRail

if TYPE_CHECKING:
    from openjiuwen.core.sys_operation import SysOperation
    from openjiuwen.harness.deep_agent import DeepAgent
    from openjiuwen.harness.revert.manager import RevertManager
    from openjiuwen.harness.workspace.workspace import Workspace

# Hold the workspace and number the round before any other rail's BEFORE_INVOKE runs.
_ROUND_PRIORITY = 10_000
# Read a tool's outcome before any other rail rewrites it.
_OUTCOME_PRIORITY = 1_000_000
# The agent's memory is kept on purpose; its directories stay out of the scans.
_KEPT_NODES = ("memory", "coding_memory")


class RevertRail(DeepAgentRail):
    """Records what every tool call changes, round by round."""

    # Lowest tier: the intent is recorded after every other rail decided the call runs.
    priority = 1

    def __init__(self, manager: "RevertManager"):
        super().__init__()
        self._manager = manager
        self._deep_agent: "DeepAgent | None" = None
        self._tools: list = []

    def callback_priority(self, event: AgentCallbackEvent) -> int:
        if event == AgentCallbackEvent.BEFORE_INVOKE:
            return _ROUND_PRIORITY
        if event in (AgentCallbackEvent.AFTER_TOOL_CALL, AgentCallbackEvent.ON_TOOL_EXCEPTION):
            return _OUTCOME_PRIORITY
        return self.priority

    @property
    def deep_agent(self) -> "DeepAgent | None":
        """The agent this rail is mounted on; its tools run revert commands."""
        return self._deep_agent

    def init(self, agent) -> None:
        self._deep_agent = agent
        self._manager.prepare_agent(agent)
        if self._manager.model_tool and not self._tools:
            from openjiuwen.harness.revert.tool import ListRevertibleOperationsTool, RevertOperationsTool

            language = self._manager.language
            self._tools = [
                ListRevertibleOperationsTool(self._manager, language), RevertOperationsTool(self._manager, language),
            ]
            for tool in self._tools:
                agent.ability_manager.add_ability(tool.card, tool)

    def uninit(self, agent) -> None:
        for tool in self._tools:
            if agent.ability_manager.get(tool.card.name) is tool.card:  # Not someone else's tool of that name.
                agent.ability_manager.remove_ability(tool.card.name)
        self._tools = []
        self._manager.restore_agent_cards()
        if self._deep_agent is agent:
            self._deep_agent = None

    def set_workspace(self, workspace: "Workspace") -> None:
        self._bind(workspace, self.sys_operation)
        super().set_workspace(workspace)

    def set_sys_operation(self, sys_operation: "SysOperation") -> None:
        self._bind(self.workspace, sys_operation)
        super().set_sys_operation(sys_operation)

    def _bind(self, workspace, sys_operation) -> None:
        if workspace is None:
            return
        sandboxed = getattr(sys_operation, "mode", OperationMode.LOCAL) == OperationMode.SANDBOX
        # A host whose agent edits another directory than its workspace (the CLI edits the cwd) names it.
        target = self._manager.workspace_root or workspace.root_path
        root = Path(target).expanduser().resolve()
        kept = set()
        for node in _KEPT_NODES:
            path = workspace.get_node_path(node)
            if path is not None:
                resolved = Path(path).expanduser().resolve()
                if root in resolved.parents:
                    kept.add(resolved.relative_to(root).as_posix())
        self._manager.bind_workspace(root, sandboxed=sandboxed, kept_dirs=frozenset(kept))

    async def before_invoke(self, ctx: AgentCallbackContext) -> None:
        if ctx.session is None or self._deep_agent is None:
            return
        self._manager.prepare_agent(self._deep_agent)  # Tools may have been reloaded.
        try:
            await self._manager.begin_round(ctx.session, self._deep_agent, getattr(ctx.inputs, "query", None))
        except Exception as exc:  # Plain callback errors are only logged; abort to stop the round.
            error = exc if isinstance(exc, BaseError) else build_error(
                StatusCode.DEEPAGENT_RUNTIME_ERROR, cause=exc, error_msg=f"revert round start failed: {exc}",
            )
            raise AbortError(reason=str(error), cause=error) from exc

    async def on_user_message(self, ctx: AgentCallbackContext) -> None:
        if ctx.session is None or self._deep_agent is None:
            return
        try:
            await self._manager.give_notes(ctx.session, self._deep_agent, ctx.context)
        except Exception as exc:  # Stop the round: the note stays queued for the next one.
            error = exc if isinstance(exc, BaseError) else build_error(
                StatusCode.DEEPAGENT_RUNTIME_ERROR, cause=exc, error_msg=f"revert note failed: {exc}",
            )
            raise AbortError(reason=str(error), cause=error) from exc

    async def after_model_call(self, ctx: AgentCallbackContext) -> None:
        # An MCP server's tool cards appear when the model is first given the tools; serialize them
        # before the calls the model just asked for run.
        if self._deep_agent is not None:
            self._manager.prepare_agent(self._deep_agent)

    async def before_tool_call(self, ctx: AgentCallbackContext) -> None:
        if ctx.session is not None:
            await self._manager.before_tool(ctx.session, ctx)

    async def after_tool_call(self, ctx: AgentCallbackContext) -> None:
        await self._manager.after_tool(ctx, ctx.exception)

    async def on_tool_exception(self, ctx: AgentCallbackContext) -> None:
        await self._manager.after_tool(ctx, ctx.exception)

    async def after_invoke(self, ctx: AgentCallbackContext) -> None:
        if ctx.session is not None:
            await self._manager.end_round(ctx.session)
