# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Node-local subscriptions for the organization message bus."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from openjiuwen.agent_teams.messager import MessagerHandler, PyZmqMessager
from openjiuwen.agent_teams.schema.events import EventMessage
from openjiuwen.core.common.logging import team_logger

_MESSAGER_RESOLVER: Callable[[str], PyZmqMessager | None] | None = None


def set_process_org_messager_resolver(resolver: Callable[[str], PyZmqMessager | None] | None) -> None:
    """Select the host-owned organization bus for a distributed session."""
    global _MESSAGER_RESOLVER
    _MESSAGER_RESOLVER = resolver


def resolve_process_org_messager(session_id: str | None) -> PyZmqMessager | None:
    if session_id and _MESSAGER_RESOLVER is not None:
        return _MESSAGER_RESOLVER(session_id)
    return None


class OrganizationSubscriptions:
    """Keep one ZeroMQ handler per topic and dispatch to each local Team."""

    def __init__(self) -> None:
        self._handlers: dict[tuple[PyZmqMessager, str], dict[str, MessagerHandler]] = {}
        self._lock = asyncio.Lock()

    async def subscribe(
        self, messager: PyZmqMessager, topic: str, team_id: str, handler: MessagerHandler,
    ) -> None:
        key = (messager, topic)
        async with self._lock:
            handlers = self._handlers.get(key)
            if handlers is not None:
                handlers[team_id] = handler
                return

            handlers = {team_id: handler}
            self._handlers[key] = handlers

            async def dispatch(message: EventMessage) -> None:
                results = await asyncio.gather(
                    *(callback(message) for callback in tuple(handlers.values())),
                    return_exceptions=True,
                )
                for result in results:
                    if isinstance(result, Exception):
                        team_logger.warning("Organization subscriber failed on topic {}: {}", topic, result)

            try:
                await messager.subscribe(topic, dispatch)
            except BaseException:
                handlers.clear()
                del self._handlers[key]
                raise

    async def unsubscribe(self, messager: PyZmqMessager, topic: str, team_id: str) -> bool:
        """Remove a local handler, returning whether it belonged to the shared bus."""
        key = (messager, topic)
        async with self._lock:
            handlers = self._handlers.get(key)
            if handlers is None or team_id not in handlers:
                return False
            if len(handlers) == 1:
                await messager.unsubscribe(topic)
                del self._handlers[key]
            del handlers[team_id]
            return True
