# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Track background execution policies independently of tool dispatch."""

from openjiuwen.core.foundation.tool.base import Tool, ToolBackgroundConfig, ToolCard


class ToolRegistry:
    """Store opted-in policies by tool name, scoped to one ability manager."""

    def __init__(self) -> None:
        self._policies: dict[str, ToolBackgroundConfig] = {}

    def sync_from_tool(self, tool: Tool) -> None:
        """Synchronize the policy declared on a concrete tool's card."""
        self.sync_from_card(tool.card)

    def sync_from_card(self, card: ToolCard) -> None:
        """Record an opted-in policy or remove an earlier one for this name."""
        if card.background.allow_background:
            self._policies[card.name] = card.background.model_copy()
        else:
            self.unregister(card.name)

    def unregister(self, tool_name: str) -> None:
        """Forget the policy for a removed tool, if present."""
        self._policies.pop(tool_name, None)

    def is_managed(self, tool_name: str) -> bool:
        """Return whether the registered tool opted into background execution."""
        return tool_name in self._policies

    def get_policy(self, tool_name: str) -> ToolBackgroundConfig | None:
        """Return a copy of the registered policy, or None when not opted in."""
        policy = self._policies.get(tool_name)
        return policy.model_copy() if policy is not None else None
