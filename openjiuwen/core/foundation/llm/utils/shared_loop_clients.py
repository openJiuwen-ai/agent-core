# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Shared async HTTP clients scoped to their connection identity and owner loop."""

import asyncio
import threading
from dataclasses import dataclass
from typing import Any, Callable, Coroutine, Generic, Hashable, Iterable, TypeVar

_Client = TypeVar("_Client")


@dataclass
class _RetiringClient(Generic[_Client]):
    client: _Client
    task: asyncio.Task[bool] | None = None


class SharedLoopClients(Generic[_Client]):
    """Reuse clients only on the loop that owns their asynchronous connections."""

    def __init__(
        self,
        close_client: Callable[[_Client], Coroutine[Any, Any, bool]],
        is_closed: Callable[[_Client], bool],
    ) -> None:
        self._close_client = close_client
        self._is_closed = is_closed
        self._clients: dict[Hashable, dict[asyncio.AbstractEventLoop, _Client]] = {}
        self._retiring: dict[asyncio.AbstractEventLoop, dict[int, _RetiringClient[_Client]]] = {}
        self._lock = threading.Lock()

    def get_or_create(self, key: Hashable, make_client: Callable[[], _Client]) -> _Client:
        """Return the connection's open client on the running loop."""
        loop = asyncio.get_running_loop()
        with self._lock:
            for cached_key, clients in list(self._clients.items()):
                for owner in [owner for owner in clients if owner.is_closed()]:
                    del clients[owner]
                if not clients:
                    del self._clients[cached_key]
            for owner in [owner for owner in self._retiring if owner.is_closed()]:
                del self._retiring[owner]
            clients = self._clients.setdefault(key, {})
            client = clients.get(loop)
            if client is None or self._is_closed(client):
                client = make_client()
                clients[loop] = client
            return client

    def _retire(self, owner: asyncio.AbstractEventLoop, client: _Client) -> _RetiringClient[_Client]:
        """Record an evicted client under the lock until its close completes."""
        return self._retiring.setdefault(owner, {}).setdefault(id(client), _RetiringClient(client))

    async def aclose(self, keys: Iterable[Hashable] | None = None) -> int:
        """Evict selected identities on every loop and close on their owner loops.

        Current-loop clients are closed before returning. Other live loops
        receive a close callback. Already closed loops can only be forgotten.
        """
        loop = asyncio.get_running_loop()
        with self._lock:
            if keys is None:
                dropped = list(self._clients.values())
                self._clients.clear()
            else:
                dropped = [self._clients.pop(key) for key in set(keys) if key in self._clients]
            retiring = []
            for clients in dropped:
                for owner, client in clients.items():
                    if not owner.is_closed():
                        retiring.append((owner, self._retire(owner, client)))
        closed = 0
        local_tasks = []
        for owner, retirement in retiring:
            if owner is loop:
                task = self._start_close(owner, retirement)
                if task is not None:
                    local_tasks.append(task)
            else:
                try:
                    owner.call_soon_threadsafe(self._start_close, owner, retirement)
                except RuntimeError:
                    self._forget(owner, retirement)
                else:
                    closed += 1
        # Dispatch every close before awaiting any one client. Cancellation of
        # the eviction caller must not strand clients owned by other loops.
        for task in local_tasks:
            closed += await asyncio.shield(task)
        return closed

    async def aclose_current_loop(self) -> int:
        """Drain active and already evicted clients before their loop shuts down."""
        loop = asyncio.get_running_loop()
        with self._lock:
            for key, clients in list(self._clients.items()):
                client = clients.pop(loop, None)
                if client is not None:
                    self._retire(loop, client)
                if not clients:
                    del self._clients[key]
            retiring = list(self._retiring.get(loop, {}).values())
        tasks = [self._start_close(loop, retirement) for retirement in retiring]
        closed = 0
        for task in tasks:
            if task is not None:
                closed += await asyncio.shield(task)
        return closed

    def close_tasks_for_loop(self, loop: asyncio.AbstractEventLoop) -> set[asyncio.Task]:
        """Tasks the loop owner must let finish during cancellation-based shutdown."""
        with self._lock:
            return {
                retirement.task for retirement in self._retiring.get(loop, {}).values()
                if retirement.task is not None and not retirement.task.done()
            }

    def _start_close(
        self, owner: asyncio.AbstractEventLoop, retirement: _RetiringClient[_Client],
    ) -> asyncio.Task[bool] | None:
        with self._lock:
            if self._retiring.get(owner, {}).get(id(retirement.client)) is not retirement:
                return None
            if retirement.task is not None:
                return retirement.task
        # Only the owner loop calls this method. Create outside the lock because
        # an eager task factory can run the close coroutine immediately.
        task = owner.create_task(self._finish_close(owner, retirement))
        with self._lock:
            retirement.task = task
        return task

    async def _finish_close(
        self, owner: asyncio.AbstractEventLoop, retirement: _RetiringClient[_Client],
    ) -> bool:
        try:
            return await self._close_client(retirement.client)
        finally:
            self._forget(owner, retirement)

    def _forget(self, owner: asyncio.AbstractEventLoop, retirement: _RetiringClient[_Client]) -> None:
        with self._lock:
            clients = self._retiring.get(owner)
            if clients is not None and clients.get(id(retirement.client)) is retirement:
                del clients[id(retirement.client)]
                if not clients:
                    del self._retiring[owner]

    def clear(self) -> None:
        """Forget all active clients without closing them, for isolated tests."""
        with self._lock:
            self._clients.clear()

    def snapshot(self) -> dict[Hashable, _Client]:
        """Return the running loop's open clients, for inspection and tests."""
        loop = asyncio.get_running_loop()
        with self._lock:
            return {
                key: clients[loop]
                for key, clients in self._clients.items()
                if loop in clients and not self._is_closed(clients[loop])
            }
