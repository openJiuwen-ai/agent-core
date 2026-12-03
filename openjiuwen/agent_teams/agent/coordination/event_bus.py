# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Coordination loop driven by events.

The loop is a thin wake-up layer — NOT a decision engine.
Events are wake-up signals; the DeepAgent handles all
behavior via team tools. The loop manages:
- Its own lifecycle (start / stop)
- Wake-up callback when events arrive
- Periodic polling timer as fallback for idle agents
"""

from __future__ import annotations

import asyncio
import contextlib
from enum import Enum
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    Optional,
    Union,
)

from pydantic import (
    BaseModel,
    Field,
)

from openjiuwen.agent_teams.schema.events import EventMessage
from openjiuwen.agent_teams.schema.team import TeamRole
from openjiuwen.core.common.logging import team_logger


EVENT_BUS_STOP_TIMEOUT_SECONDS = 5.0
# How long ``_run_loop`` may block waiting for an event before re-checking
# the ``_running`` flag. Purely a lifecycle liveness tick, not a business
# timeout.
EVENT_BUS_GET_TIMEOUT_SECONDS = 1.0


# ------------------------------------------------------
# Inner event types (local to the coordination layer)
# ------------------------------------------------------


class InnerEventType(str, Enum):
    """Event types generated inside the coordination layer."""

    USER_INPUT = "user_input"
    POLL_MAILBOX = "coordination_poll_mailbox"
    POLL_TASK = "coordination_poll_task"
    # One-shot board survey on member startup (F_69), the counterpart of the
    # startup mailbox sweep. Kept distinct from the periodic POLL_TASK: the
    # board survey must run exactly once, when the member comes up, not on
    # every tick — a teammate re-scanning an unchanged board would burn a
    # round each interval.
    INITIAL_POLL_TASK = "coordination_initial_poll_task"
    REFRESH_TEAM_CONTEXT = "refresh_team_context"
    # Scheduler wake echo (F_62): the kernel converts a *self-published* task
    # event — which the coordination self-filter drops — into this inner
    # event so the leader-side scheduler still observes board changes the
    # leader process itself performed. No coordination handler listens to it.
    SCHEDULER_SCAN = "scheduler_scan"
    SHUTDOWN = "shutdown"


class InnerEventMessage(BaseModel):
    """Internal event message, isolated from cross-process EventMessage."""

    event_type: InnerEventType
    payload: Dict[str, Any] = Field(default_factory=dict)


CoordinationEvent = Union[InnerEventMessage, EventMessage]
"""Union type for all events handled by the coordination loop."""

WakeCallback = Callable[[CoordinationEvent], Awaitable[None]]
"""Called with the full event when the loop is woken up."""


class EventBus:
    """Event-driven wake-up loop for team coordination.

    Two wake-up paths, same callback:
    1. Event-driven: transport/MessageBus events
       trigger immediate wake-up.
    2. Polling timer: periodic fallback for idle
       agents, catches missed events.

    All decision logic lives in the DeepAgent —
    this class only manages lifecycle and wake-up.
    """

    def __init__(
        self,
        *,
        role: TeamRole,
        mailbox_poll_interval: float = 30.0,
        task_poll_interval: float = 30.0,
    ) -> None:
        self._role = role
        self._mailbox_poll_interval = mailbox_poll_interval
        self._task_poll_interval = task_poll_interval
        # ``wake_callback`` is bound at ``start()``; constructing the bus
        # before the dispatcher exists is intentional, so the kernel can
        # hand the bus to the dispatcher as a poll controller and only
        # wire ``dispatcher.dispatch`` back in at start time.
        self._wake_callback: Optional[WakeCallback] = None
        self._running = False
        self._polls_paused = False
        # Generation of the currently running loop, incremented by each
        # ``start()``. Shutdown sentinels carry the generation they were
        # created for, and a loop only honors a sentinel whose generation
        # matches its own. This keeps a sentinel stranded by a ``stop()``
        # race window (the loop had already exited via the get-timeout
        # path, or was cancelled while the sentinel was still queued)
        # from instantly killing the NEXT loop.
        self._generation = 0
        # Human-agent avatars never run periodic polls: their POLL_MAILBOX
        # / POLL_TASK inner events are muted at the dispatcher, so a timer
        # would only spin uselessly. Derive the capability from role once
        # here so start() / resume_polls() share a single decision point.
        self._periodic_poll_enabled = role != TeamRole.HUMAN_AGENT
        self._event_queue: asyncio.Queue[CoordinationEvent] = asyncio.Queue()
        self._loop_task: Optional[asyncio.Task[None]] = None
        self._mailbox_poll_task: Optional[asyncio.Task[None]] = None
        self._task_poll_task: Optional[asyncio.Task[None]] = None

    # ------------------------------------------------------
    # Properties
    # ------------------------------------------------------

    @property
    def role(self) -> TeamRole:
        """Return the role that owns this loop."""
        return self._role

    @property
    def is_running(self) -> bool:
        """Whether the background loop is active."""
        return self._running

    @property
    def polls_paused(self) -> bool:
        """Whether periodic polling is paused."""
        return self._polls_paused

    # ------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------

    async def start(self, *, wake_callback: Optional[WakeCallback] = None) -> None:
        """Start the event loop and polling timer.

        The wake callback is bound here rather than at construction so
        the coordination kernel can break the bus ↔ dispatcher
        circular dependency: build bus → build dispatcher (with bus as
        poll controller) → start bus with dispatcher.dispatch.
        Passing ``None`` keeps any previously bound callback (or
        ``None`` for tests that exercise the bus without a dispatcher).
        """
        if self._running:
            return
        if wake_callback is not None:
            self._wake_callback = wake_callback
        team_logger.info("EventBus[{}] starting", self._role.value)
        self._generation += 1
        self._running = True
        self._loop_task = asyncio.create_task(self._run_loop())
        self._start_poll_tasks()

    async def stop(self) -> None:
        """Stop loops, cancel poll timer, unsubscribe."""
        if not self._running:
            return
        team_logger.info("EventBus[{}] stopping", self._role.value)
        # Snapshot before the first await: a concurrent start() is
        # admitted the moment ``_running`` flips to False, and while this
        # coroutine is suspended that start() bumps ``_generation`` and
        # replaces ``_loop_task`` / the poll tasks. Sampling after it
        # would arm the sentinel with the NEW generation (the restarted
        # loop would honor it and die — the born-dead zombie again), and
        # the unconditional cleanup would wipe the new references.
        stopped_generation = self._generation
        loop_task = self._loop_task
        mailbox_poll_task = self._mailbox_poll_task
        task_poll_task = self._task_poll_task
        self._running = False
        # Reset pause flag before touching the poll tasks so partial failures
        # below still leave the state machine consistent: a subsequent start()
        # must not inherit a stale ``_polls_paused = True`` from a prior
        # pause_polls().
        self._polls_paused = False

        # Cancel polling timers
        for task in (mailbox_poll_task, task_poll_task):
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        # Clear only what this stop() still owns: an interleaved start()
        # may have installed fresh poll tasks while we were suspended.
        if self._mailbox_poll_task is mailbox_poll_task:
            self._mailbox_poll_task = None
        if self._task_poll_task is task_poll_task:
            self._task_poll_task = None

        # Stop event loop
        if loop_task is not None:
            await self._event_queue.put(
                InnerEventMessage(
                    event_type=InnerEventType.SHUTDOWN,
                    payload={"generation": stopped_generation},
                ),
            )
            try:
                await asyncio.wait_for(
                    loop_task,
                    timeout=EVENT_BUS_STOP_TIMEOUT_SECONDS,
                )
            except (
                asyncio.TimeoutError,
                asyncio.CancelledError,
            ):
                loop_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await loop_task
            # Same ownership check as the poll tasks above.
            if self._loop_task is loop_task:
                self._loop_task = None

    async def pause_polls(self) -> None:
        """Stop periodic poll tasks but keep the main event loop running.

        The loop can still receive transport events; only the
        periodic mailbox/task polling is suspended.
        """
        if self._polls_paused:
            return
        team_logger.info("EventBus[{}] pausing polls", self._role.value)
        for task in (self._mailbox_poll_task, self._task_poll_task):
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._mailbox_poll_task = None
        self._task_poll_task = None
        self._polls_paused = True

    async def resume_polls(self) -> None:
        """Restart periodic poll tasks after a pause.

        A no-op for roles with periodic polling disabled (human-agent
        avatars): ``_start_poll_tasks`` skips the timers, the pause flag
        still clears so the state machine stays consistent.
        """
        if not self._polls_paused or not self._running:
            return
        team_logger.info("EventBus[{}] resuming polls", self._role.value)
        self._start_poll_tasks()
        self._polls_paused = False

    # ------------------------------------------------------
    # Event ingress
    # ------------------------------------------------------

    async def enqueue(
        self,
        event: CoordinationEvent,
    ) -> None:
        # team_logger.debug("received message {}", event)
        """Push an event into the processing queue."""
        await self._event_queue.put(event)

    def discard_pending_events(self) -> None:
        """Drop undispatched events from a failed coordination start."""
        while not self._event_queue.empty():
            self._event_queue.get_nowait()
            self._event_queue.task_done()

    # ------------------------------------------------------
    # Internal
    # ------------------------------------------------------

    def _start_poll_tasks(self) -> None:
        """Spawn the periodic mailbox/task poll loops, if enabled.

        Shared by ``start`` and ``resume_polls`` so the role gate lives
        in one place. Human-agent avatars have ``_periodic_poll_enabled``
        False (their POLL_* events are muted at the dispatcher and the
        avatar is driven by its controller's Inbox plus team events
        rendered as controller notifications, not by autonomous board /
        mailbox sweeps), so this is a no-op for them.
        """
        if not self._periodic_poll_enabled:
            return
        self._mailbox_poll_task = asyncio.create_task(
            self._poll_loop(InnerEventType.POLL_MAILBOX, self._mailbox_poll_interval),
        )
        self._task_poll_task = asyncio.create_task(
            self._poll_loop(InnerEventType.POLL_TASK, self._task_poll_interval),
        )

    async def _run_loop(self) -> None:
        """Background task: drain queue, invoke callback."""
        # Capture the generation at spawn time: a concurrent start() /
        # stop() interleaving shifts ``self._generation`` mid-flight, and
        # this loop must judge the sentinel against the generation it
        # was spawned for, not whatever the instance currently holds
        # (the stopped loop would otherwise honor the NEW generation it
        # never ran under, or vice versa).
        generation = self._generation
        while self._running:
            try:
                event = await asyncio.wait_for(
                    self._event_queue.get(),
                    timeout=EVENT_BUS_GET_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                continue

            if isinstance(event, InnerEventMessage) and event.event_type == InnerEventType.SHUTDOWN:
                self._event_queue.task_done()
                if event.payload.get("generation") == generation:
                    break
                # Stale sentinel from an earlier stop() whose loop had
                # already exited (get-timeout path) or was cancelled while
                # the sentinel was still queued. The current generation
                # must keep serving events.
                team_logger.warning(
                    "EventBus[{}] dropped stale shutdown sentinel (generation {})",
                    self._role.value,
                    event.payload.get("generation"),
                )
                continue

            try:
                if self._wake_callback:
                    await self._wake_callback(event)
            except asyncio.CancelledError:
                # Distinguish a cancellation aimed at the loop task
                # itself (the stop() timeout path cancels it) — which
                # must be honored and re-raised — from one leaking out
                # of the callback while this task has no pending cancel
                # request. Swallowing the latter keeps the bus alive:
                # re-raising it would kill the consumer while
                # ``is_running`` stays True, the same zombie as a
                # stranded sentinel via an independent path.
                task = asyncio.current_task()
                if task is None or task.cancelling() > 0:
                    raise
                team_logger.warning(
                    "EventBus[{}] swallowed cancellation leaked from wake_callback for {}",
                    self._role.value,
                    getattr(event, "event_type", "unknown"),
                )
            except Exception:
                event_type = getattr(event, "event_type", "unknown")
                team_logger.exception(
                    "EventBus: error in wake_callback for %s",
                    event_type,
                )
            finally:
                self._event_queue.task_done()

    async def _poll_loop(
        self,
        event_type: InnerEventType,
        interval: float,
    ) -> None:
        """Periodic fallback: enqueue a poll event
        every ``interval`` seconds.

        Each poll concern (mailbox, task) runs its own
        instance with independent interval and event type.
        """
        while self._running:
            await asyncio.sleep(interval)
            if not self._running:
                break
            await self.enqueue(
                InnerEventMessage(event_type=event_type),
            )


__all__ = [
    "CoordinationEvent",
    "EventBus",
    "InnerEventMessage",
    "InnerEventType",
    "WakeCallback",
]
