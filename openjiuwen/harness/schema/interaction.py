# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Interaction domain objects used by the session-scoped DeepAgent loop.

The objects in this module deliberately do not contain JiuwenSwarm protocol
types.  A session receives either a complete user ``inputs`` mapping or an
instruction to resume the current persistent goal.  It returns an output
consumer only when the calling request acquired the single consumer lease.
"""
from __future__ import annotations

import asyncio
import copy
import uuid
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import Context, copy_context
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, Dict, Literal, Optional
from weakref import WeakValueDictionary

from openjiuwen.core.session.stream import OutputSchema

if TYPE_CHECKING:
    from openjiuwen.harness.deep_agent import DeepAgent


class InteractionPhase(str, Enum):
    """Internal lifecycle phase of one session-scoped interaction loop."""

    IDLE = "idle"
    RUNNING = "running"
    TERMINATED = "terminated"


class InputDispatchMode(str, Enum):
    """Routing policy for a user input while a round is active."""

    FOLLOW_UP = "follow_up"
    STEER = "steer"


@dataclass(frozen=True)
class SendInputRequest:
    """A host request to dispatch input through the interaction loop.

    ``inputs[\"query\"]`` is the only source of user text.  The complete
    mapping is retained so existing DeepAgent invocation metadata (for example
    conversation id and trusted directories) travels with the work item.
    The query may also be an ``InteractiveInput`` for interrupt recovery;
    ``mode`` applies only to user text.
    """

    request_id: str
    inputs: Dict[str, object]
    mode: Optional[InputDispatchMode] = None


@dataclass(frozen=True)
class RoundWorkItem:
    """One unit of work consumed by the single interaction supervisor."""

    kind: Literal["user", "goal", "background"]
    request_id: Optional[str]
    inputs: Dict[str, object]
    context: Dict[str, object] = field(default_factory=dict)
    is_follow_up: bool = False

    @classmethod
    def user(
        cls,
        *,
        request_id: Optional[str],
        inputs: Dict[str, object],
        is_follow_up: bool = False,
        reset_loop: bool = True,
    ) -> "RoundWorkItem":
        """Build an isolated user work item from host supplied inputs."""
        return cls(
            kind="user",
            request_id=request_id,
            inputs=copy.deepcopy(inputs),
            context={"reset_loop": reset_loop},
            is_follow_up=is_follow_up,
        )

    @classmethod
    def goal(
        cls,
        *,
        inputs: Dict[str, object],
        goal_id: str,
        revision: int,
        session_id: str,
    ) -> "RoundWorkItem":
        """Build a goal work item wholly owned by openjiuwen."""
        return cls(
            kind="goal",
            request_id=None,
            inputs=copy.deepcopy(inputs),
            context={
                "goal_id": goal_id,
                "revision": revision,
                "session_id": session_id,
                "reset_loop": True,
            },
        )

    @classmethod
    def background(cls, request_id: str) -> "RoundWorkItem":
        """Internal follow-up work. Its query is scheduler metadata, not user text."""
        return cls("background", request_id, {"query": "background_tool_notification"},
                   {"reset_loop": True}, is_follow_up=True)

    @property
    def query(self) -> object:
        """The task-loop query; intentionally derived from ``inputs`` only."""
        return self.inputs["query"]

    @property
    def reset_loop(self) -> bool:
        return bool(self.context.get("reset_loop", True))


@dataclass
class ActiveInteractionRound:
    """Bookkeeping for the work item currently executed by the supervisor."""

    work: RoundWorkItem
    task_id: Optional[str] = None

    @property
    def run_kind(self) -> Literal["user", "goal", "background"]:
        return self.work.kind

    @property
    def run_context(self) -> Dict[str, object]:
        return self.work.context

    @property
    def goal_id(self) -> Optional[str]:
        return self.work.context.get("goal_id")

    @property
    def revision(self) -> Optional[int]:
        return self.work.context.get("revision")


class InteractionEventType(str, Enum):
    """Interaction-originated events transported through an output stream."""

    GOAL_UPDATED = "goal.updated"
    EXECUTION_ERROR = "execution.error"


@dataclass(frozen=True)
class InteractionEvent:
    """Structured event emitted by the interaction output producer."""

    type: InteractionEventType
    payload: Dict[str, object] = field(default_factory=dict)

    def to_output_schema(self) -> OutputSchema:
        return OutputSchema(type=self.type.value, index=0, payload=copy.deepcopy(self.payload))

    @classmethod
    def goal_updated(cls, goal: Optional[Dict[str, object]]) -> InteractionEvent:
        return cls(
            type=InteractionEventType.GOAL_UPDATED,
            payload={"goal": copy.deepcopy(goal)},
        )

    @classmethod
    def execution_error(
        cls,
        *,
        code: str,
        message: str,
        goal: Optional[Dict[str, object]] = None,
    ) -> InteractionEvent:
        payload: Dict[str, object] = {"code": code, "message": message}
        if goal is not None:
            payload["goal"] = copy.deepcopy(goal)
        return cls(type=InteractionEventType.EXECUTION_ERROR, payload=payload)


@dataclass(frozen=True)
class RoundOutcome:
    """Result of one agent-executed interaction round.

    ``next_work`` is decided by the agent; DeepAgent is responsible for
    enqueueing it.
    """

    next_work: Optional[RoundWorkItem] = None
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    waiting_for_input: bool | None = None


class InteractionControlLock(asyncio.Lock):
    """Let queued control requests settle before the supervisor closes idle output."""

    def __init__(self) -> None:
        super().__init__()
        self._pending = 0
        self._drained = asyncio.Event()

    async def acquire(self) -> bool:
        self._pending += 1
        self._drained.clear()
        try:
            return await super().acquire()
        finally:
            self._pending -= 1
            if not self._pending:
                self._drained.set()

    @asynccontextmanager
    async def when_idle(self) -> AsyncIterator[None]:
        # A host can reuse a reader, inspect the goal, then resume. Each step
        # reacquires this lock. Do not close that reader between queued steps.
        while True:
            await super().acquire()
            if not self._pending:
                break
            self.release()
            await self._drained.wait()
        try:
            yield
        finally:
            self.release()


@dataclass
class OutputLease:
    """The one host currently allowed to consume interaction output."""

    token: str
    closed: asyncio.Event
    finishing: bool = False
    allow_background_rounds: bool = True
    background_request_id: str | None = None
    execution_context: Context | None = None
    queue: deque[Any] = field(default_factory=deque, repr=False, compare=False)
    readable: asyncio.Event = field(default_factory=asyncio.Event, repr=False, compare=False)
    resuming: bool = False


class InteractionOutputStream:
    """Opaque, closeable handle returned to the owner of an output lease."""

    def __init__(self, agent: DeepAgent, lease: OutputLease) -> None:
        self._agent = agent
        self._lease = lease
        self._closed = False

    def __aiter__(self) -> InteractionOutputStream:
        return self

    async def __anext__(self) -> Any:
        if self._closed:
            raise StopAsyncIteration
        item = await self._agent.next_output(self._lease)
        if item is None:
            self._closed = True
            raise StopAsyncIteration
        return item

    async def aclose(self) -> None:
        await self.close()

    async def close(self, *, abort_active_round: bool = True) -> None:
        """Release this stream only; stale streams cannot release a newer one."""
        if self._closed:
            return
        self._closed = True
        await self._agent.detach_output(
            self._lease.token,
            abort_active_round=abort_active_round,
        )


class OutputLeaseManager:
    """Route new output to one reader while earlier readers drain their own tails."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._lease: Optional[OutputLease] = None
        self._draining: WeakValueDictionary[str, OutputLease] = WeakValueDictionary()
        self._closed = False

    def has_consumer(self) -> bool:
        return self._lease is not None and not self._lease.closed.is_set()

    def current_lease(self) -> Optional[OutputLease]:
        lease = self._lease
        if lease is None or lease.closed.is_set():
            return None
        return lease

    def current_token(self) -> Optional[str]:
        lease = self.current_lease()
        return lease.token if lease is not None else None

    async def attach(
        self,
        *,
        allow_background_rounds: bool = True,
        background_request_id: str | None = None,
        resume_goal: bool = False,
    ) -> Optional[OutputLease]:
        async with self._lock:
            if self._closed:
                return None
            previous = self.current_lease()
            if previous is not None:
                if not resume_goal or not previous.finishing or previous.resuming:
                    return None
                # Keep the old tail readable. A late detach must not cancel
                # work belonging to the resumed goal's new reader.
                self._draining[previous.token] = previous
            lease = OutputLease(
                token=uuid.uuid4().hex, closed=asyncio.Event(),
                allow_background_rounds=allow_background_rounds,
                background_request_id=background_request_id,
                execution_context=copy_context() if background_request_id is not None else None,
            )
            self._lease = lease
            return lease

    async def detach(self, token: str, *, discard_buffer: bool = True) -> bool:
        async with self._lock:
            current = self.current_token() == token
            lease = self._lease if current else self._draining.pop(token, None)
            if lease is None:
                return False
            if current:
                self._lease = None
            lease.closed.set()
            lease.readable.set()
            if discard_buffer:
                lease.queue.clear()
            # Only the active reader can discard scheduled work or abort a round.
            return current

    async def finish_current(self) -> None:
        """Request an end after buffered chunks drain. A goal may still resume."""
        async with self._lock:
            lease = self._lease
            if lease is None or lease.closed.is_set() or lease.finishing:
                return
            lease.finishing = True
            lease.readable.set()

    @asynccontextmanager
    async def resume_goal_output(self) -> AsyncIterator[bool]:
        """Hold a foreground reader's end until the goal commit settles.

        The caller holds the control lock. Never hold the output lock across
        persistence: shutdown must be able to close and wake this reader.
        """
        async with self._lock:
            lease = self.current_lease()
            if lease is not None and lease.background_request_id is None:
                lease.resuming = True
            else:
                lease = None
        if lease is None:
            yield False
            return
        committed = False
        try:
            yield True
            committed = True
        finally:
            async with self._lock:
                lease.resuming = False
                if committed and self._lease is lease:
                    lease.finishing = False
                lease.readable.set()

    async def emit(self, item: Any, *, expected_token: Optional[str] = None) -> None:
        async with self._lock:
            lease = self.current_lease()
            if self._closed or lease is None or lease.finishing:
                return
            if expected_token is not None and lease.token != expected_token:
                return
            lease.queue.append(item)
            lease.readable.set()

    async def next_item(self, lease: OutputLease) -> Optional[Any]:
        while True:
            async with self._lock:
                if lease.closed.is_set():
                    return None
                if self._lease is not lease and self._draining.get(lease.token) is not lease:
                    return None
                if lease.queue:
                    return lease.queue.popleft()
                if lease.finishing and not lease.resuming:
                    if self._lease is lease:
                        self._lease = None
                    else:
                        self._draining.pop(lease.token, None)
                    lease.closed.set()
                    return None
                lease.readable.clear()
            await lease.readable.wait()

    async def shutdown(self) -> None:
        async with self._lock:
            self._closed = True
            for lease in (self._lease, *self._draining.values()):
                if lease is None:
                    continue
                lease.closed.set()
                lease.readable.set()
                lease.queue.clear()
            self._lease = None
            self._draining.clear()


__all__ = [
    "ActiveInteractionRound",
    "InteractionPhase",
    "RoundOutcome",
    "InputDispatchMode",
    "InteractionOutputStream",
    "OutputLease",
    "OutputLeaseManager",
    "SendInputRequest",
    "InteractionEvent",
    "InteractionEventType",
    "RoundWorkItem",
]
