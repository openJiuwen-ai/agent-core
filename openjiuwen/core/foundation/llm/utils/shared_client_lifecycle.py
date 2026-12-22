# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Per-event-loop ownership of shared asynchronous LLM clients."""

from __future__ import annotations

import asyncio
import threading
import weakref
from collections.abc import AsyncGenerator, Callable, Iterable
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import Generic, Protocol, TypeVar

from openjiuwen.core.common.logging import logger

_LOOP_POOLS_ATTRIBUTE = "_openjiuwen_llm_client_pools"
_FOREIGN_CLOSE_TIMEOUT_SECONDS = 5.0


class _AsyncClient(Protocol):
    """Protocol for asynchronous SDK clients managed by SharedAsyncClientPool."""

    async def close(self) -> None:
        """Close the client and release underlying network resources."""


ClientT = TypeVar("ClientT", bound=_AsyncClient)


@dataclass(eq=False)
class _CloseBatch(Generic[ClientT]):
    clients: list[ClientT]
    completed: Future[int] = field(default_factory=Future)
    task: asyncio.Task[None] | None = None
    closed: int = 0


@dataclass(eq=False)
class _LoopPool(Generic[ClientT]):
    owner: weakref.ReferenceType[asyncio.AbstractEventLoop]
    clients: dict[tuple, ClientT] = field(default_factory=dict)
    pending: set[_CloseBatch[ClientT]] = field(default_factory=set)
    finalizer: AsyncGenerator[None, None] | None = None


class SharedAsyncClientPool(Generic[ClientT]):
    """Reuse a connection identity only within its owning event loop."""

    def __init__(self, client_label: str):
        self._client_label = client_label
        self._lock = threading.Lock()
        # The loop owns its clients and finalizer. Either may refer back to the
        # loop, so a process-wide index must never keep either one alive.
        self._loop_pools: weakref.WeakSet[_LoopPool[ClientT]] = weakref.WeakSet()

    def get(
        self,
        key: tuple,
        build_client: Callable[[], ClientT],
        on_created: Callable[[ClientT], None],
        unbound_clients: dict[tuple, ClientT],
    ) -> ClientT:
        """Acquire a cached client bound to the current loop when available."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # Preserve synchronous acquisition until the first running loop
            # claims the client. Admin close can also evict it before then.
            with self._lock:
                client = unbound_clients.get(key)
                if client is not None:
                    return client
                client = build_client()
                unbound_clients[key] = client
            on_created(client)
            return client

        with self._lock:
            pools = getattr(loop, _LOOP_POOLS_ATTRIBUTE, None)
            if pools is None:
                pools = {}
                setattr(loop, _LOOP_POOLS_ATTRIBUTE, pools)
            pool = pools.get(self)
            if pool is None:
                pool = _LoopPool(weakref.ref(loop))
                pools[self] = pool
                self._loop_pools.add(pool)
            client = pool.clients.get(key)
            if client is not None:
                return client
            client = unbound_clients.pop(key, None)
            if client is not None:
                self._publish_client(pool, key, client)
                return client

        client = build_client()
        # Fresh clients become visible to an admin eviction when published.
        # Construction is synchronous on the owner and does not need the lock.
        with self._lock:
            self._publish_client(pool, key, client)
        on_created(client)
        return client

    def _publish_client(self, pool: _LoopPool[ClientT], key: tuple, client: ClientT) -> None:
        if pool.finalizer is None:
            self._register_finalizer(pool)
        pool.clients[key] = client

    def _register_finalizer(self, pool: _LoopPool[ClientT]) -> None:
        async def finalize() -> AsyncGenerator[None, None]:
            try:
                yield
            finally:
                with self._lock:
                    pool.finalizer = None
                    clients = _take_clients(pool.clients, None)
                    pending = list(pool.pending)
                for batch in pending:
                    # Runner cancels outstanding tasks before shutting down
                    # async generators. Any unfinished batch is still owned
                    # here and can be drained before the loop closes.
                    self._start_close(pool, batch)
                if pending:
                    await asyncio.gather(*(batch.task for batch in pending), return_exceptions=True)
                await self._close_clients(clients)

        finalizer = finalize()
        # Prime synchronously in the owner so its async-generator shutdown
        # hook is registered before this client can make a request.
        try:
            finalizer.__anext__().send(None)
        except StopIteration:
            pass
        pool.finalizer = finalizer

    async def aclose(
        self,
        unbound_clients: dict[tuple, ClientT],
        keys: set[tuple] | None = None,
    ) -> None:
        """Evict matching identities across loops and close them on their owners."""
        batches = []
        unavailable = 0
        with self._lock:
            unbound = _take_clients(unbound_clients, keys)
            for pool in self._loop_pools:
                clients = _take_clients(pool.clients, keys)
                if not clients:
                    continue
                owner = pool.owner()
                if owner is None or owner.is_closed():
                    unavailable += len(clients)
                    continue
                batch = _CloseBatch(clients)
                pool.pending.add(batch)
                batches.append((owner, pool, batch))

        current = asyncio.get_running_loop()
        local = []
        foreign = []
        for owner, pool, batch in batches:
            if owner is current:
                self._start_close(pool, batch)
                local.append(_observe_close(batch.completed))
                continue
            try:
                owner.call_soon_threadsafe(self._start_close, pool, batch)
            except RuntimeError:
                # The owner may have closed after the cache was detached.
                with self._lock:
                    pool.pending.discard(batch)
                unavailable += len(batch.clients)
                continue
            if owner.is_running():
                foreign.append(_observe_close(batch.completed))
            else:
                logger.debug(f"Deferred closing {self._client_label}(s) until their event loop resumes")

        if unavailable:
            logger.debug(f"Skipped closing {unavailable} {self._client_label}(s) on closed event loops")
        closed = await self._close_clients(unbound)
        if local:
            closed += sum(await asyncio.shield(asyncio.gather(*local)))
        if foreign:
            done, pending = await asyncio.wait(foreign, timeout=_FOREIGN_CLOSE_TIMEOUT_SECONDS)
            closed += sum(future.result() for future in done)
            if pending:
                logger.warning(f"Timed out waiting for {self._client_label} cleanup on another event loop")
        if keys is not None and closed:
            logger.info(f"Closed {closed} {self._client_label}(s) for removed/updated model config")

    def _start_close(self, pool: _LoopPool[ClientT], batch: _CloseBatch[ClientT]) -> None:
        if not batch.completed.done() and (batch.task is None or batch.task.done()):
            batch.task = asyncio.create_task(self._drain_close(pool, batch))

    async def _drain_close(self, pool: _LoopPool[ClientT], batch: _CloseBatch[ClientT]) -> None:
        while batch.clients:
            # Keep the current client pending if its close is cancelled during
            # owner shutdown. The owner finalizer will retry it if needed.
            batch.closed += await self._close_client(batch.clients[-1])
            batch.clients.pop()
        with self._lock:
            pool.pending.discard(batch)
        batch.completed.set_result(batch.closed)

    async def _close_clients(self, clients: Iterable[ClientT]) -> int:
        closed = 0
        for client in clients:
            closed += await self._close_client(client)
        return closed

    async def _close_client(self, client: ClientT) -> bool:
        try:
            await client.close()
            return True
        except RuntimeError as exc:
            if "Event loop is closed" in str(exc):
                logger.debug(f"Skipped closing {self._client_label} on already-closed event loop: {exc}")
            else:
                logger.warning(f"Error closing {self._client_label}: {exc}")
        except Exception as exc:  # pragma: no cover - defensive cleanup
            logger.warning(f"Error closing {self._client_label}: {exc}")
        return False


def _take_clients(client_cache: dict[tuple, ClientT], keys: set[tuple] | None) -> list[ClientT]:
    if keys is None:
        clients = list(client_cache.values())
        client_cache.clear()
        return clients
    return [client_cache.pop(key) for key in keys if key in client_cache]


def _observe_close(completed: Future[int]) -> asyncio.Future[int]:
    """Observe the owner's cleanup without retaining or propagating cancellation from the waiter."""
    waiter = asyncio.get_running_loop().create_future()
    waiter_ref = weakref.ref(waiter)

    def deliver(result: Future[int]) -> None:
        target = waiter_ref()
        if target is None:
            return

        def finish() -> None:
            if not target.done():
                target.set_result(result.result())

        try:
            target.get_loop().call_soon_threadsafe(finish)
        except RuntimeError:
            pass  # The observing loop may have closed before the owner finished.

    completed.add_done_callback(deliver)
    return waiter
