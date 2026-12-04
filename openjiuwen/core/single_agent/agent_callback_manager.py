# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
"""AgentCallbackManager Class Definition"""

import asyncio
from types import BuiltinMethodType, MethodType
from typing import Optional

from openjiuwen.core.single_agent.rail.base import AgentCallbackEvent, AgentRail, AnyAgentCallback, AgentCallbackContext


class AgentCallbackManager:
    """Manager for Middlewares.

    Supports both function-style and middleware-style callbacks with priority ordering.
    """

    def __init__(self, agent_id, event_namespace: Optional[str] = None):
        self.agent_id = agent_id
        self.event_namespace = event_namespace or agent_id
        self._sync_callbacks: dict[AgentCallbackEvent, list[tuple[AnyAgentCallback, AnyAgentCallback]]] = {}

    async def register_callback(
        self, event: AgentCallbackEvent, callback: AnyAgentCallback, priority: int = 100
    ) -> "AgentCallbackManager":
        """Register an agent callback for an event.

        Args:
            event: The agent callback event to register for
            callback: The callback function (sync or async)
            priority: Execution priority (higher = runs first)

        Returns:
            self for chaining
        """
        if not asyncio.iscoroutinefunction(callback):
            wrappers = self._sync_callbacks.setdefault(event, [])
            for original, wrapper in wrappers:
                if self._same_callback(original, callback):
                    callback = wrapper
                    break
            else:
                original = callback

                async def async_wrapper(ctx: AgentCallbackContext, sync_callback=original):
                    sync_callback(ctx)

                wrappers.append((original, async_wrapper))
                callback = async_wrapper

        agent_event = self._get_agent_event(event)
        from openjiuwen.core.runner import Runner

        await Runner.callback_framework.register(agent_event, callback, priority=priority)
        return self

    async def register_rail(self, rail: AgentRail, agent: "object") -> "AgentCallbackManager":
        """Register a rail instance.

        Args:
            rail: AgentRail instance
            agent: BaseAgent instance (for tool registration)

        Returns:
            self for chaining
        """
        for event, callback in rail.get_callbacks().items():
            await self.register_callback(event, callback, rail.callback_priority(event))

        return self

    async def unregister_rail(self, rail: AgentRail, agent: "object") -> None:
        """Unregister a rail instance.

        Args:
            rail: AgentRail instance to remove
            agent: BaseAgent instance (for tool removal)
        """
        for event, callback in rail.get_callbacks().items():
            await self.unregister(event, callback)

    async def unregister(self, event: AgentCallbackEvent, callback: AnyAgentCallback) -> None:
        """Unregister a hook callback.

        Args:
            event: The hook event
            callback: The callback to remove
        """
        agent_event = self._get_agent_event(event)
        from openjiuwen.core.runner import Runner

        wrappers = self._sync_callbacks.get(event, [])
        for original, wrapper in wrappers:
            if self._same_callback(original, callback):
                callback = wrapper
                break
        await Runner.callback_framework.unregister(agent_event, callback)
        remaining = [(original, wrapper) for original, wrapper in wrappers if wrapper is not callback]
        if remaining:
            self._sync_callbacks[event] = remaining
        else:
            self._sync_callbacks.pop(event, None)

    async def clear(self, event: Optional[AgentCallbackEvent] = None) -> None:
        """Clear hooks.

        Args:
            event: Specific event to clear, or None to clear all
        """
        from openjiuwen.core.runner import Runner

        if event:
            agent_event = self._get_agent_event(event)
            await Runner.callback_framework.unregister_event(agent_event)
            self._sync_callbacks.pop(event, None)
        else:
            for e in AgentCallbackEvent:
                agent_event = self._get_agent_event(e)
                await Runner.callback_framework.unregister_event(agent_event)
            self._sync_callbacks.clear()

    def has_hooks(self, event: AgentCallbackEvent) -> bool:
        """Check if any hooks are registered for an event.

        Args:
            event: The hook event to check

        Returns:
            True if hooks are registered
        """
        agent_event = self._get_agent_event(event)
        from openjiuwen.core.runner import Runner

        return len(Runner.callback_framework.list_callbacks(agent_event)) > 0

    async def execute(
        self,
        event: AgentCallbackEvent,
        ctx: AgentCallbackContext,
    ) -> AgentCallbackContext:
        """Execute all hooks for an event.

        Args:
            event: The hook event
            ctx: The hook context

        Returns:
            The (potentially modified) context
        """
        from openjiuwen.core.runner import Runner

        agent_event = self._get_agent_event(event)
        await Runner.callback_framework.trigger(agent_event, ctx)
        return ctx

    @staticmethod
    def _same_callback(original: AnyAgentCallback, callback: AnyAgentCallback) -> bool:
        if original is callback:
            return True
        if not isinstance(original, (MethodType, BuiltinMethodType)):
            return False
        if type(original) is not type(callback):
            return False
        return original.__self__ is callback.__self__ and original == callback

    def _get_agent_event(self, event: AgentCallbackEvent) -> str:
        """Unified generation of event name with instance prefix to avoid duplicate name

        Args:
            event: Original callback event

        Returns:
            Event name string prefixed with the callback namespace
        """
        return f"{self.event_namespace}_{event}"
