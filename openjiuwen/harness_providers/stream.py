# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Bounded single-consumer observation stream shared by harness providers."""

from __future__ import annotations

import asyncio
from collections import deque

from openjiuwen.harness_protocol import (
    TERMINAL_TURN_EVENT_KINDS,
    HarnessProtocolError,
    HarnessStateError,
    HarnessEvent,
    TurnEventKind,
    TurnLifecycleEvent,
)


class EventBufferClosed(RuntimeError):
    """Internal signal used to wake a blocked producer during shutdown."""


class BoundedEventBuffer:
    """A closable FIFO whose required events use blocking backpressure."""

    def __init__(self, capacity: int) -> None:
        self._capacity = capacity
        self._items: deque[HarnessEvent] = deque()
        self._condition = asyncio.Condition()
        self._closed = False
        self._consumer_active = False
        self._consumer_generation = 0
        self._active_generation: int | None = None

    def _lease_revoked(self, lease_id: int | None) -> bool:
        """Return whether ``lease_id`` no longer matches the active consumer lease."""
        return lease_id is not None and self._active_generation != lease_id

    async def put(self, event: HarnessEvent) -> None:
        """Append one event, blocking while the bounded buffer is full."""

        async with self._condition:
            while len(self._items) >= self._capacity and not self._closed:
                await self._condition.wait()
            if self._closed:
                raise EventBufferClosed("harness event buffer is closed")
            self._items.append(event)
            self._condition.notify_all()

    async def get(self, *, lease_id: int | None = None) -> HarnessEvent | None:
        """Return the next event, or ``None`` after close, drain, or lease loss."""

        async with self._condition:
            while not self._items and not self._closed:
                if self._lease_revoked(lease_id):
                    return None
                await self._condition.wait()
            if self._lease_revoked(lease_id) or not self._items:
                return None
            event = self._items.popleft()
            self._condition.notify_all()
            return event

    async def peek(self, *, lease_id: int | None = None) -> HarnessEvent | None:
        """Inspect the next event without freeing producer capacity."""

        async with self._condition:
            while not self._items and not self._closed:
                if self._lease_revoked(lease_id):
                    return None
                await self._condition.wait()
            if self._lease_revoked(lease_id):
                return None
            return self._items[0] if self._items else None

    async def close(self) -> None:
        """Close the producer side and wake all blocked readers and writers."""

        async with self._condition:
            self._closed = True
            self._condition.notify_all()

    def cursor(self, *, turn_id: str | None = None, per_turn: bool = False) -> "BufferedEventCursor":
        """Acquire the single consumer lease and return a cursor."""

        if self._consumer_active:
            raise HarnessStateError("the harness observation stream already has an active consumer")
        self._consumer_generation += 1
        self._active_generation = self._consumer_generation
        self._consumer_active = True
        return BufferedEventCursor(
            self,
            expected_turn_id=turn_id,
            per_turn=per_turn,
            lease_id=self._active_generation,
        )

    def release_consumer(self, *, lease_id: int | None = None) -> None:
        """Release the consumer lease.  The operation is idempotent."""

        if lease_id is None or self._active_generation == lease_id:
            self._consumer_active = False
            self._active_generation = None

    async def release_consumer_and_notify(self, *, lease_id: int | None = None) -> None:
        """Release the consumer lease and wake any blocked readers."""

        self.release_consumer(lease_id=lease_id)
        async with self._condition:
            self._condition.notify_all()


class BufferedEventCursor:
    """Cycle-long or finite-turn view over one ``BoundedEventBuffer``."""

    def __init__(
        self,
        buffer: BoundedEventBuffer,
        *,
        expected_turn_id: str | None,
        per_turn: bool,
        lease_id: int | None = None,
    ) -> None:
        self._buffer = buffer
        self._expected_turn_id = expected_turn_id
        self._per_turn = per_turn
        self._lease_id = lease_id
        self._selected_turn_id: str | None = None
        self._closed = False

    def __aiter__(self) -> "BufferedEventCursor":
        return self

    async def __anext__(self) -> HarnessEvent:
        try:
            return await self._next_event()
        except asyncio.CancelledError:
            # ``__anext__`` is not an async generator, so a cancelled waiter
            # never reaches the ``aclose`` calls below. Release the lease here
            # or the stream stays owned by a dead consumer forever.
            await self.aclose()
            raise

    async def _next_event(self) -> HarnessEvent:
        if self._closed:
            raise StopAsyncIteration

        while True:
            if self._per_turn and self._selected_turn_id is None:
                # Validate a requested Turn against the queue head before
                # removing it.  A pop-then-push-back sequence can race a
                # producer that immediately fills the released slot and lose
                # the STARTED event.
                event = await self._buffer.peek(lease_id=self._lease_id)
            else:
                event = await self._buffer.get(lease_id=self._lease_id)
            if event is None:
                if self._closed:
                    raise StopAsyncIteration
                selected_turn_id = self._selected_turn_id
                await self.aclose()
                if self._per_turn and selected_turn_id is not None:
                    raise HarnessProtocolError(
                        f"harness event stream closed before turn {selected_turn_id!r} terminated"
                    )
                raise StopAsyncIteration

            if not self._per_turn:
                return event

            payload = event.event
            if self._selected_turn_id is None:
                is_started = isinstance(payload, TurnLifecycleEvent) and payload.kind is TurnEventKind.STARTED
                if not is_started:
                    skipped = await self._buffer.get(lease_id=self._lease_id)
                    if skipped is None and self._closed:
                        raise StopAsyncIteration
                    continue
                if self._expected_turn_id is not None and event.turn_id != self._expected_turn_id:
                    await self.aclose()
                    raise HarnessStateError(
                        "requested turn is not the next unconsumed turn: "
                        f"expected {self._expected_turn_id!r}, found {event.turn_id!r}"
                    )
                consumed = await self._buffer.get(lease_id=self._lease_id)
                if consumed is None:
                    if self._closed:
                        raise StopAsyncIteration
                    await self.aclose()
                    raise HarnessProtocolError("harness event stream changed while selecting a turn")
                event = consumed
                payload = event.event
                self._selected_turn_id = event.turn_id

            selected_turn_id = self._selected_turn_id
            is_terminal = (
                event.turn_id == selected_turn_id
                and isinstance(payload, TurnLifecycleEvent)
                and payload.kind in TERMINAL_TURN_EVENT_KINDS
            )
            if is_terminal:
                await self.aclose()
            return event

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._buffer.release_consumer_and_notify(lease_id=self._lease_id)


__all__ = ["BoundedEventBuffer", "BufferedEventCursor", "EventBufferClosed"]
