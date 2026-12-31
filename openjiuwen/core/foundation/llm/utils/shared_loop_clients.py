# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Shared async HTTP clients scoped to their connection identity and owner loop."""

from __future__ import annotations

import asyncio
import inspect
import threading
import weakref
from collections.abc import AsyncGenerator, Callable, Coroutine, Hashable, Iterable
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import Any, Generic, TypeVar

_Client = TypeVar("_Client")
_LOOP_POOLS_ATTRIBUTE = "_openjiuwen_llm_client_pools"
_FOREIGN_CLOSE_TIMEOUT_SECONDS = 5.0


@dataclass(eq=False)
class _RetiringClient(Generic[_Client]):
    client: _Client
    completed: Future[bool] = field(default_factory=Future)
    task: asyncio.Task[bool] | None = None


@dataclass(eq=False)
class _LoopPool(Generic[_Client]):
    owner: weakref.ReferenceType[asyncio.AbstractEventLoop]
    clients: dict[Hashable, _Client] = field(default_factory=dict)
    retiring: dict[int, _RetiringClient[_Client]] = field(default_factory=dict)
    finalizer: AsyncGenerator[None, None] | None = None


class SharedLoopClients(Generic[_Client]):
    """Reuse clients only on the loop that owns their asynchronous connections."""

    def __init__(
        self,
        close_client: Callable[[_Client], Coroutine[Any, Any, bool]],
        is_closed: Callable[[_Client], bool],
    ) -> None:
        self._close_client = close_client
        self._is_closed = is_closed
        self._unbound: dict[Hashable, _Client] = {}
        # Each event loop owns its _LoopPool so the process-wide index never
        # retains closed loops or their SDK transports past garbage collection.
        self._loop_pools: weakref.WeakSet[_LoopPool[_Client]] = weakref.WeakSet()
        self._fallback_pools: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _LoopPool[_Client]] = (
            weakref.WeakKeyDictionary()
        )
        self._lock = threading.Lock()

    def _client_is_closed(self, client: _Client) -> bool:
        result = self._is_closed(client)
        if inspect.iscoroutine(result):
            result.close()
            return False
        return result if isinstance(result, bool) else False

    def _existing_pool_for_loop(self, loop: asyncio.AbstractEventLoop) -> _LoopPool[_Client] | None:
        pools = getattr(loop, _LOOP_POOLS_ATTRIBUTE, None)
        if isinstance(pools, dict):
            return pools.get(self)
        return self._fallback_pools.get(loop)

    def _pool_for_loop(self, loop: asyncio.AbstractEventLoop) -> _LoopPool[_Client]:
        pool = self._existing_pool_for_loop(loop)
        if pool is not None:
            return pool
        pool = _LoopPool(weakref.ref(loop))
        try:
            pools = getattr(loop, _LOOP_POOLS_ATTRIBUTE, None)
            if not isinstance(pools, dict):
                pools = {}
                setattr(loop, _LOOP_POOLS_ATTRIBUTE, pools)
            pools[self] = pool
        except AttributeError:
            self._fallback_pools[loop] = pool
        self._loop_pools.add(pool)
        return pool

    def get_or_create(self, key: Hashable, make_client: Callable[[], _Client]) -> _Client:
        """Return the connection's open client on the running loop (or unbound slot if synchronous)."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            with self._lock:
                client = self._unbound.get(key)
                if client is None or self._client_is_closed(client):
                    client = make_client()
                    self._unbound[key] = client
                return client

        with self._lock:
            pool = self._pool_for_loop(loop)
            return self._claim_or_create(pool, key, make_client)

    def _claim_or_create(
        self,
        pool: _LoopPool[_Client],
        key: Hashable,
        make_client: Callable[[], _Client],
    ) -> _Client:
        client = pool.clients.get(key)
        if client is not None and not self._client_is_closed(client):
            return client
        unbound = self._unbound.pop(key, None)
        if unbound is not None and not self._client_is_closed(unbound):
            self._publish_client(pool, key, unbound)
            return unbound
        client = make_client()
        self._publish_client(pool, key, client)
        return client

    def _publish_client(self, pool: _LoopPool[_Client], key: Hashable, client: _Client) -> None:
        if pool.finalizer is None:
            self._register_finalizer(pool)
        pool.clients[key] = client

    def _register_finalizer(self, pool: _LoopPool[_Client]) -> None:
        async def finalize() -> AsyncGenerator[None, None]:
            try:
                yield
            finally:
                with self._lock:
                    if pool.finalizer is finalizer:
                        pool.finalizer = None
                owner = pool.owner()
                if owner is not None and not owner.is_closed():
                    try:
                        running = asyncio.get_running_loop()
                    except RuntimeError:
                        running = None
                    if running is owner:
                        await self.aclose_current_loop()

        finalizer = finalize()
        # Prime synchronously on the owning loop so loop.shutdown_asyncgens()
        # drains pooled clients automatically on standard asyncio.run() exit.
        try:
            finalizer.__anext__().send(None)
        except StopIteration:
            pass
        pool.finalizer = finalizer

    def _retire(self, pool: _LoopPool[_Client], client: _Client) -> _RetiringClient[_Client]:
        """Record an evicted client under the lock until its close completes."""
        return pool.retiring.setdefault(id(client), _RetiringClient(client))

    def _collect_evictions(
        self,
        keys: set[Hashable] | None,
    ) -> tuple[list[_Client], list[tuple[asyncio.AbstractEventLoop, _LoopPool[_Client], _RetiringClient[_Client]]]]:
        with self._lock:
            unbound = _pop_matching(self._unbound, keys)
            retiring: list[tuple[asyncio.AbstractEventLoop, _LoopPool[_Client], _RetiringClient[_Client]]] = []
            for pool in list(self._loop_pools):
                evicted = _pop_matching(pool.clients, keys)
                if not evicted:
                    continue
                owner = pool.owner()
                if owner is None or owner.is_closed():
                    continue
                for client in evicted:
                    retiring.append((owner, pool, self._retire(pool, client)))
            return unbound, retiring

    async def aclose(self, keys: Iterable[Hashable] | None = None) -> int:
        """Evict selected identities on every loop and close on their owner loops.

        Current-loop and running-foreign-loop clients are closed before
        returning. Paused live loops receive a close callback to run when they
        resume. Already closed loops are dropped without cross-loop awaiting.
        """
        loop = asyncio.get_running_loop()
        target_keys = None if keys is None else set(keys)
        unbound, retiring = self._collect_evictions(target_keys)

        closed = 0
        local_tasks: list[asyncio.Task[bool]] = []
        foreign_waiters: list[asyncio.Future[bool]] = []
        # Dispatch every close before awaiting any one client so cancellation
        # of the eviction caller never strands clients owned by other loops.
        for owner, pool, retirement in retiring:
            if owner is loop:
                task = self._start_close(owner, pool, retirement)
                if task is not None:
                    local_tasks.append(task)
            else:
                waiter = _observe_close(retirement.completed, loop) if owner.is_running() else None
                try:
                    owner.call_soon_threadsafe(self._start_close, owner, pool, retirement)
                except RuntimeError:
                    self._forget(pool, retirement)
                else:
                    if waiter is not None:
                        foreign_waiters.append(waiter)
                    else:
                        closed += 1

        for client in unbound:
            closed += int(await self._close_client(client))
        for task in local_tasks:
            closed += int(await asyncio.shield(task))
        if foreign_waiters:
            done, _ = await asyncio.wait(foreign_waiters, timeout=_FOREIGN_CLOSE_TIMEOUT_SECONDS)
            closed += sum(int(waiter.result()) for waiter in done)
        return closed

    async def aclose_current_loop(self) -> int:
        """Drain active and already evicted clients before their loop shuts down."""
        loop = asyncio.get_running_loop()
        with self._lock:
            pool = self._existing_pool_for_loop(loop)
            if pool is None:
                return 0
            for client in pool.clients.values():
                self._retire(pool, client)
            pool.clients.clear()
            retiring = list(pool.retiring.values())
        tasks = [self._start_close(loop, pool, retirement) for retirement in retiring]
        closed = 0
        for task in tasks:
            if task is not None:
                closed += int(await asyncio.shield(task))
        return closed

    def close_tasks_for_loop(self, loop: asyncio.AbstractEventLoop) -> set[asyncio.Task]:
        """Tasks the loop owner must let finish during cancellation-based shutdown."""
        with self._lock:
            pool = self._existing_pool_for_loop(loop)
            if pool is None:
                return set()
            return {
                retirement.task
                for retirement in pool.retiring.values()
                if retirement.task is not None and not retirement.task.done()
            }

    def _start_close(
        self,
        owner: asyncio.AbstractEventLoop,
        pool: _LoopPool[_Client],
        retirement: _RetiringClient[_Client],
    ) -> asyncio.Task[bool] | None:
        with self._lock:
            if pool.retiring.get(id(retirement.client)) is not retirement or retirement.completed.done():
                return None
            if retirement.task is not None and not retirement.task.done():
                return retirement.task
        # Only the owner loop calls this method. Create outside the lock because
        # an eager task factory can run the close coroutine immediately.
        task = owner.create_task(self._finish_close(pool, retirement))
        with self._lock:
            if not retirement.completed.done():
                retirement.task = task
        return task

    async def _finish_close(
        self,
        pool: _LoopPool[_Client],
        retirement: _RetiringClient[_Client],
    ) -> bool:
        completed = False
        result = False
        try:
            result = bool(await self._close_client(retirement.client))
            completed = True
            return result
        finally:
            if completed:
                self._forget(pool, retirement)
                if not retirement.completed.done():
                    retirement.completed.set_result(result)
            else:
                # Keep interrupted retirements pending so shutdown_asyncgens()
                # or aclose_current_loop() can finish closing the transport.
                with self._lock:
                    if retirement.task is asyncio.current_task():
                        retirement.task = None

    def _forget(self, pool: _LoopPool[_Client], retirement: _RetiringClient[_Client]) -> None:
        with self._lock:
            if pool.retiring.get(id(retirement.client)) is retirement:
                del pool.retiring[id(retirement.client)]

    def clear(self) -> None:
        """Forget all active clients without closing them, for isolated tests."""
        with self._lock:
            self._unbound.clear()
            for pool in list(self._loop_pools):
                pool.clients.clear()

    def snapshot(self) -> dict[Hashable, _Client]:
        """Return the running loop's open clients (or unbound clients if synchronous), for inspection and tests."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            with self._lock:
                return {key: client for key, client in self._unbound.items() if not self._client_is_closed(client)}
        with self._lock:
            pool = self._existing_pool_for_loop(loop)
            if pool is None:
                return {}
            return {key: client for key, client in pool.clients.items() if not self._client_is_closed(client)}


def _pop_matching(clients: dict[Hashable, _Client], keys: set[Hashable] | None) -> list[_Client]:
    if keys is None:
        evicted = list(clients.values())
        clients.clear()
        return evicted
    return [clients.pop(key) for key in keys if key in clients]


def _observe_close(
    completed: Future[bool],
    observer_loop: asyncio.AbstractEventLoop,
) -> asyncio.Future[bool]:
    """Observe an owner loop's cleanup without retaining or propagating cancellation from the waiter."""
    waiter: asyncio.Future[bool] = observer_loop.create_future()
    waiter_ref = weakref.ref(waiter)

    def deliver(done_future: Future[bool]) -> None:
        target = waiter_ref()
        if target is None:
            return
        value = done_future.result()

        def finish() -> None:
            if not target.done():
                target.set_result(value)

        try:
            observer_loop.call_soon_threadsafe(finish)
        except RuntimeError:
            pass

    completed.add_done_callback(deliver)
    return waiter
