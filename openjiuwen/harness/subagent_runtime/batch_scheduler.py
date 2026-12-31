# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Batch subagent fan-out scheduler with parent-child slot borrowing.

When an agent delegates a batch of subagent tasks under a shared concurrency
ceiling (``max_concurrency``) and a running child subagent delegates a nested
batch, naive semaphore acquisition deadlocks as soon as waiting parents occupy
all slots.

:class:`BorrowableSlotPool` and :class:`BatchSubagentScheduler` eliminate nested
deadlocks while strictly preserving the global active-worker ceiling:

- Root task groups acquire slots normally from the pool.
- Nested task groups reuse their waiting parent's already-held slot as one
  guaranteed execution lane, opportunistically reserve any *currently free*
  extra slots without blocking, and partition tasks across ``reserved + 1``
  sequential buckets inside an :class:`asyncio.TaskGroup`.
"""

from __future__ import annotations

import asyncio
import contextvars
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from openjiuwen.core.common.logging import logger

BATCH_GROUP_STARTED_EVENT_TYPE = "batch.started"
BATCH_GROUP_FINISHED_EVENT_TYPE = "batch.finished"


@dataclass(frozen=True)
class BatchLineage:
    """Immutable lineage context propagated across nested subagent batches."""

    group_id: str
    depth: int = 0
    parent_subagent_id: str | None = None
    root_delegation_id: str | None = None


_ACTIVE_BATCH_LINEAGE: contextvars.ContextVar[BatchLineage | None] = contextvars.ContextVar(
    "openjiuwen_active_batch_lineage",
    default=None,
)


def current_batch_lineage() -> BatchLineage | None:
    """Return the active :class:`BatchLineage` in the current async task, if any."""
    return _ACTIVE_BATCH_LINEAGE.get()


@asynccontextmanager
async def batch_lineage_scope(lineage: BatchLineage):
    """Bind ``lineage`` for the duration of an async child subagent execution."""
    token = _ACTIVE_BATCH_LINEAGE.set(lineage)
    try:
        yield lineage
    finally:
        _ACTIVE_BATCH_LINEAGE.reset(token)


@dataclass(frozen=True)
class BatchTaskSpec:
    """Specification for a single subagent task within a batch fan-out."""

    task_id: str
    query: str
    subagent_type: str = "general"
    context: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class BatchTaskOutcome:
    """Normalized execution result for one task in a batch group."""

    task_id: str
    status: str
    output: Any = None
    error: str | None = None
    subagent_id: str | None = None


@dataclass(frozen=True)
class BatchGroupResult:
    """Aggregated result of a batch subagent fan-out group in input order."""

    group_id: str
    status: str
    depth: int
    tasks: tuple[BatchTaskOutcome, ...]
    summary: str


@dataclass(frozen=True)
class BatchGroupEvent:
    """Lifecycle telemetry emitted when a batch group starts or finishes."""

    event_type: str
    group_id: str
    depth: int
    status: str
    task_count: int
    completed_count: int = 0
    parent_subagent_id: str | None = None
    root_delegation_id: str | None = None


BatchTaskExecutor = Callable[[BatchTaskSpec, BatchLineage], Awaitable[Any]]
BatchEventListener = Callable[[BatchGroupEvent], None]


class BorrowableSlotPool:
    """Async concurrency pool supporting non-blocking extra slot reservation for nested groups."""

    def __init__(self, max_concurrency: int) -> None:
        self._capacity = max(1, int(max_concurrency))
        self._available = self._capacity
        self._waiters: deque[asyncio.Future[None]] = deque()

    @property
    def capacity(self) -> int:
        """Maximum concurrent active execution slots."""
        return self._capacity

    @property
    def available(self) -> int:
        """Currently free slots observable in the running event loop."""
        return self._available

    def _wake_waiters(self, max_to_wake: int) -> None:
        woken = 0
        while woken < max_to_wake and self._available > 0 and self._waiters:
            waiter = self._waiters.popleft()
            if not waiter.done():
                waiter.set_result(None)
                woken += 1

    async def acquire_one(self) -> None:
        """Block until one slot becomes available and claim it."""
        while self._available <= 0:
            waiter = asyncio.get_running_loop().create_future()
            self._waiters.append(waiter)
            try:
                await waiter
            except BaseException:
                if not waiter.done():
                    waiter.cancel()
                elif not waiter.cancelled():
                    self._wake_waiters(1)
                raise
        self._available -= 1

    async def try_acquire_up_to(self, requested: int) -> int:
        """Non-blockingly claim up to ``requested`` currently free slots."""
        target = max(0, int(requested))
        if target == 0 or self._available <= 0:
            return 0
        granted = min(target, self._available)
        self._available -= granted
        return granted

    def release_nowait(self, count: int = 1) -> None:
        """Synchronously return ``count`` claimed slots without yielding to the event loop."""
        returned = max(0, int(count))
        if returned == 0:
            return
        if self._available + returned > self._capacity:
            raise ValueError("Released more slots than pool capacity")
        self._available += returned
        self._wake_waiters(returned)

    async def release(self, count: int = 1) -> None:
        """Return ``count`` previously claimed slots back to the pool."""
        self.release_nowait(count)

    def current_active_lane(self) -> _SlotLaneLease | None:
        """Return the innermost live slot lane held in the current async context for this pool."""
        for lease in reversed(_HELD_SLOT_LANES.get()):
            if lease.pool is self and lease.active:
                return lease
        return None

    @asynccontextmanager
    async def bind_held_lane(self):
        """Bind a live slot-ownership token for the duration of an already-acquired lane."""
        lease = _SlotLaneLease(pool=self)
        token = _HELD_SLOT_LANES.set((*_HELD_SLOT_LANES.get(), lease))
        try:
            yield lease
        finally:
            lease.active = False
            _HELD_SLOT_LANES.reset(token)

    @asynccontextmanager
    async def slot(self):
        """Async context manager acquiring and releasing a single root slot."""
        await self.acquire_one()
        try:
            async with self.bind_held_lane():
                yield
        finally:
            self.release_nowait(1)


@dataclass
class _SlotLaneLease:
    """Live token proving the current async execution lane holds a slot in ``pool``."""

    pool: BorrowableSlotPool
    active: bool = True
    borrow_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


_HELD_SLOT_LANES: contextvars.ContextVar[tuple[_SlotLaneLease, ...]] = contextvars.ContextVar(
    "openjiuwen_held_slot_lanes",
    default=(),
)


def _summarize_outcomes(outcomes: Sequence[BatchTaskOutcome]) -> str:
    total = len(outcomes)
    succeeded = sum(1 for item in outcomes if item.status == "completed")
    failed = total - succeeded
    if total == 0:
        return "No subagent tasks scheduled."
    if failed == 0:
        return f"Completed all {total} subagent task(s)."
    return f"Completed {succeeded}/{total} subagent task(s); {failed} failed."


class BatchSubagentScheduler:
    """Execute subagent batches with depth limits and deadlock-free nested slot borrowing."""

    def __init__(
        self,
        *,
        max_concurrency: int = 5,
        max_depth: int = 3,
        slot_pool: BorrowableSlotPool | None = None,
        event_listener: BatchEventListener | None = None,
    ) -> None:
        self._max_depth = max(1, int(max_depth))
        self._pool = slot_pool or BorrowableSlotPool(max_concurrency)
        self._event_listener = event_listener

    @property
    def max_concurrency(self) -> int:
        """Configured maximum concurrent active leaf workers."""
        return self._pool.capacity

    @property
    def max_depth(self) -> int:
        """Maximum allowed subagent delegation nesting depth."""
        return self._max_depth

    @property
    def slot_pool(self) -> BorrowableSlotPool:
        """Underlying borrowable slot pool."""
        return self._pool

    def _emit(self, event: BatchGroupEvent) -> None:
        if self._event_listener is None:
            return
        try:
            self._event_listener(event)
        except Exception as exc:
            logger.warning(
                "[BatchSubagentScheduler] event_listener raised %s: %s",
                type(exc).__name__,
                exc,
            )

    async def _run_one_task(
        self,
        index: int,
        spec: BatchTaskSpec,
        child_lineage: BatchLineage,
        executor: BatchTaskExecutor,
        outcomes: list[BatchTaskOutcome | None],
    ) -> None:
        sub_id = f"sub_{child_lineage.group_id}_{index}_{spec.task_id}"
        scoped_lineage = BatchLineage(
            group_id=child_lineage.group_id,
            depth=child_lineage.depth,
            parent_subagent_id=sub_id,
            root_delegation_id=child_lineage.root_delegation_id,
        )
        try:
            async with batch_lineage_scope(scoped_lineage):
                output = await executor(spec, scoped_lineage)
        except Exception as exc:
            outcomes[index] = BatchTaskOutcome(
                task_id=spec.task_id,
                status="error",
                error=str(exc) or exc.__class__.__name__,
                subagent_id=sub_id,
            )
            return

        outcomes[index] = BatchTaskOutcome(
            task_id=spec.task_id,
            status="completed",
            output=output,
            subagent_id=sub_id,
        )

    @staticmethod
    def _build_child_lineage(
        group_id: str,
        parent_lineage: BatchLineage | None,
        delegation_id: str | None,
    ) -> BatchLineage:
        inherited = parent_lineage if parent_lineage is not None else current_batch_lineage()
        parent_depth = inherited.depth if inherited is not None else 0
        parent_sub_id = inherited.parent_subagent_id if inherited is not None else None
        root_id = (inherited.root_delegation_id if inherited is not None else None) or delegation_id or group_id
        return BatchLineage(
            group_id=group_id,
            depth=parent_depth + 1,
            parent_subagent_id=parent_sub_id,
            root_delegation_id=root_id,
        )

    async def execute_batch(
        self,
        tasks: Sequence[BatchTaskSpec],
        executor: BatchTaskExecutor,
        *,
        parent_lineage: BatchLineage | None = None,
        delegation_id: str | None = None,
    ) -> BatchGroupResult:
        """Execute ``tasks`` in parallel while preserving ordering and preventing nested deadlocks."""
        group_id = f"group_{uuid.uuid4().hex[:10]}"
        lineage = self._build_child_lineage(group_id, parent_lineage, delegation_id)

        if lineage.depth > self._max_depth:
            return BatchGroupResult(
                group_id=group_id,
                status="error",
                depth=lineage.depth,
                tasks=(),
                summary=(f"Subagent max depth exceeded: requested depth {lineage.depth}, limit {self._max_depth}."),
            )

        if not tasks:
            return BatchGroupResult(
                group_id=group_id,
                status="completed",
                depth=lineage.depth,
                tasks=(),
                summary=_summarize_outcomes(()),
            )

        self._emit(
            BatchGroupEvent(
                event_type=BATCH_GROUP_STARTED_EVENT_TYPE,
                group_id=group_id,
                depth=lineage.depth,
                status="running",
                task_count=len(tasks),
                parent_subagent_id=lineage.parent_subagent_id,
                root_delegation_id=lineage.root_delegation_id,
            )
        )

        outcomes: list[BatchTaskOutcome | None] = [None] * len(tasks)
        parent_lane = self._pool.current_active_lane()
        try:
            await self._dispatch_group(
                tasks=tasks,
                parent_lane=parent_lane,
                child_lineage=lineage,
                executor=executor,
                outcomes=outcomes,
            )
        except asyncio.CancelledError:
            completed_so_far = sum(1 for item in outcomes if item is not None and item.status == "completed")
            self._emit(
                BatchGroupEvent(
                    event_type=BATCH_GROUP_FINISHED_EVENT_TYPE,
                    group_id=group_id,
                    depth=lineage.depth,
                    status="cancelled",
                    task_count=len(tasks),
                    completed_count=completed_so_far,
                    parent_subagent_id=lineage.parent_subagent_id,
                    root_delegation_id=lineage.root_delegation_id,
                )
            )
            raise

        ordered = tuple(item for item in outcomes if item is not None)
        completed_count = sum(1 for item in ordered if item.status == "completed")
        status = "completed" if completed_count == len(ordered) else "error"
        self._emit(
            BatchGroupEvent(
                event_type=BATCH_GROUP_FINISHED_EVENT_TYPE,
                group_id=group_id,
                depth=lineage.depth,
                status=status,
                task_count=len(ordered),
                completed_count=completed_count,
                parent_subagent_id=lineage.parent_subagent_id,
                root_delegation_id=lineage.root_delegation_id,
            )
        )
        return BatchGroupResult(
            group_id=group_id,
            status=status,
            depth=lineage.depth,
            tasks=ordered,
            summary=_summarize_outcomes(ordered),
        )

    async def _dispatch_group(
        self,
        *,
        tasks: Sequence[BatchTaskSpec],
        parent_lane: _SlotLaneLease | None,
        child_lineage: BatchLineage,
        executor: BatchTaskExecutor,
        outcomes: list[BatchTaskOutcome | None],
    ) -> None:
        indexed_tasks = list(enumerate(tasks))
        if parent_lane is None:
            await self._dispatch_root_group(indexed_tasks, child_lineage, executor, outcomes)
            return
        await self._dispatch_nested_group(
            indexed_tasks,
            parent_lane,
            child_lineage,
            executor,
            outcomes,
        )

    async def _dispatch_root_group(
        self,
        indexed_tasks: Sequence[tuple[int, BatchTaskSpec]],
        child_lineage: BatchLineage,
        executor: BatchTaskExecutor,
        outcomes: list[BatchTaskOutcome | None],
    ) -> None:
        async def run_root(index: int, spec: BatchTaskSpec) -> None:
            async with self._pool.slot():
                await self._run_one_task(index, spec, child_lineage, executor, outcomes)

        async with asyncio.TaskGroup() as tg:
            for index, spec in indexed_tasks:
                tg.create_task(run_root(index, spec), name=f"subagent-{index}-{spec.task_id}")

    async def _dispatch_nested_group(
        self,
        indexed_tasks: Sequence[tuple[int, BatchTaskSpec]],
        parent_lane: _SlotLaneLease,
        child_lineage: BatchLineage,
        executor: BatchTaskExecutor,
        outcomes: list[BatchTaskOutcome | None],
    ) -> None:
        # Nested fan-out: serialize reuse of the parent's held lane + reserve free extra slots.
        async with parent_lane.borrow_lock:
            reserved_extra = await self._pool.try_acquire_up_to(max(0, len(indexed_tasks) - 1))
            try:
                worker_count = min(len(indexed_tasks), reserved_extra + 1)
                buckets = [indexed_tasks[idx::worker_count] for idx in range(worker_count)]

                async def run_bucket(bucket: Sequence[tuple[int, BatchTaskSpec]]) -> None:
                    async with self._pool.bind_held_lane():
                        for index, spec in bucket:
                            await self._run_one_task(index, spec, child_lineage, executor, outcomes)

                async with asyncio.TaskGroup() as tg:
                    for idx, bucket in enumerate(buckets):
                        tg.create_task(run_bucket(bucket), name=f"subagent-nested-{idx}")
            finally:
                if reserved_extra > 0:
                    self._pool.release_nowait(reserved_extra)
