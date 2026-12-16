# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tool that commits the current invoke into TTSE induction without asking the user."""

from __future__ import annotations

import json
from typing import Any

from openjiuwen.agent_evolving.prompts.sections.ttse import TTSE_COMMIT_TOOL_NAME

_COMMIT_DESCRIPTION = (
    "Write reusable FACT/TIP lessons from the current task into the TTSE bank. "
    "Call this during the TTSE self-check when the round contains an environment fact "
    "or a capability-selection hint. Do not ask the user first. "
    "Do not call it for one-off errors, session details, or rules that belong in a Skill."
)


def create_ttse_commit_tool(rail: Any) -> Any:
    """Build the rail-owned commit tool.

    The tool freezes the active invoke and schedules the existing induction
    pipeline. It does not stage an approval.
    """
    from openjiuwen.core.foundation.tool import LocalFunction, ToolCard, ToolExposure

    async def commit_ttse_induction() -> str:
        result = await rail.commit_current_invoke()
        return json.dumps(result, ensure_ascii=False)

    class _CommitTool(LocalFunction):
        """Forward the scheduler callback so the rail can find this invoke."""

        accepts_tool_callback_context = True

        async def invoke(self, inputs: dict, **kwargs) -> str:
            ctx = kwargs.get("_tool_callback_context")
            result = await rail.commit_current_invoke(ctx=ctx)
            return json.dumps(result, ensure_ascii=False)

    card = ToolCard(
        id=TTSE_COMMIT_TOOL_NAME,
        name=TTSE_COMMIT_TOOL_NAME,
        description=_COMMIT_DESCRIPTION,
        input_params={"type": "object", "properties": {}, "required": []},
        parallel_safe=False,
        idempotent=False,
        stateless=False,
        exposure=ToolExposure.DIRECT,
    )
    # Progressive disclosure defers tools that do not declare exposure. The
    # self-check must call this tool in the same turn, so keep it direct.
    card.set_exposure_declared(True)
    return _CommitTool(card=card, func=commit_ttse_induction)


__all__ = ["TTSE_COMMIT_TOOL_NAME", "create_ttse_commit_tool"]
