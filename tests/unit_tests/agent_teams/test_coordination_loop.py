# coding: utf-8
"""Tests for the coordination loop wake-up pattern."""

from __future__ import annotations

import asyncio

import pytest

from openjiuwen.agent_teams.agent.coordination.event_bus import (
    CoordinationEvent,
    EventBus,
    InnerEventMessage,
    InnerEventType,
)
from openjiuwen.agent_teams.schema.team import TeamRole
from openjiuwen.agent_teams.schema.events import (
    EventMessage,
    TeamEvent,
)


@pytest.mark.asyncio
@pytest.mark.level0
async def test_message_event_wakes_loop():
    """MESSAGE event triggers wake_callback."""
    woke: list[CoordinationEvent] = []

    async def on_wake(event: CoordinationEvent) -> None:
        woke.append(event)

    loop = EventBus(role=TeamRole.LEADER)
    await loop.start(wake_callback=on_wake)

    event = EventMessage(
        event_type=TeamEvent.MESSAGE,
        payload={"content": "hello"},
    )
    await loop.enqueue(event)
    await asyncio.sleep(0.05)
    await loop.stop()

    assert len(woke) == 1
    assert woke[0].event_type == TeamEvent.MESSAGE


@pytest.mark.asyncio
@pytest.mark.level0
async def test_task_event_wakes_loop():
    """TASK_COMPLETED event triggers wake_callback."""
    woke: list[CoordinationEvent] = []

    async def on_wake(event: CoordinationEvent) -> None:
        woke.append(event)

    loop = EventBus(role=TeamRole.TEAMMATE)
    await loop.start(wake_callback=on_wake)

    event = EventMessage(
        event_type=TeamEvent.TASK_COMPLETED,
        payload={"task_id": "t1"},
    )
    await loop.enqueue(event)
    await asyncio.sleep(0.05)
    await loop.stop()

    assert len(woke) == 1
    assert woke[0].event_type == TeamEvent.TASK_COMPLETED


@pytest.mark.asyncio
@pytest.mark.level1
async def test_multiple_events_wake_in_order():
    """Events are processed FIFO."""
    woke: list[CoordinationEvent] = []

    async def on_wake(event: CoordinationEvent) -> None:
        woke.append(event)

    loop = EventBus(role=TeamRole.LEADER)
    await loop.start(wake_callback=on_wake)

    for et in [
        TeamEvent.MESSAGE,
        TeamEvent.TASK_COMPLETED,
        TeamEvent.BROADCAST,
    ]:
        await loop.enqueue(
            EventMessage(event_type=et, payload={}),
        )

    await asyncio.sleep(0.1)
    await loop.stop()

    assert [e.event_type for e in woke] == [
        TeamEvent.MESSAGE,
        TeamEvent.TASK_COMPLETED,
        TeamEvent.BROADCAST,
    ]


@pytest.mark.asyncio
@pytest.mark.level1
async def test_no_callback_does_not_crash():
    """Loop without callback still processes events."""
    loop = EventBus(role=TeamRole.LEADER)
    await loop.start()

    await loop.enqueue(
        EventMessage(event_type=TeamEvent.MESSAGE, payload={}),
    )
    await asyncio.sleep(0.05)
    await loop.stop()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_human_agent_bus_does_not_start_poll_timers():
    """A human-agent avatar's bus runs no periodic poll timers.

    Its POLL_MAILBOX / POLL_TASK inner events are muted at the
    dispatcher, so spawning the timers would only spin uselessly. The
    main event loop still runs (transport events are still delivered);
    only the periodic poll tasks stay absent.
    """
    loop = EventBus(role=TeamRole.HUMAN_AGENT)
    await loop.start()

    assert loop.is_running
    assert loop._mailbox_poll_task is None
    assert loop._task_poll_task is None

    await loop.stop()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_non_human_bus_starts_poll_timers():
    """Leader / teammate buses keep the periodic poll fallback."""
    for role in (TeamRole.LEADER, TeamRole.TEAMMATE):
        loop = EventBus(role=role)
        await loop.start()

        assert loop._mailbox_poll_task is not None
        assert loop._task_poll_task is not None

        await loop.stop()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_human_agent_resume_polls_stays_noop():
    """resume_polls must not resurrect poll timers for a human agent.

    Without the role gate in ``_start_poll_tasks``, a MESSAGE-driven
    ``resume_polls`` (after a STANDBY pause) would spawn the timers the
    avatar must never run. The pause flag still clears so the bus state
    machine stays consistent.
    """
    loop = EventBus(role=TeamRole.HUMAN_AGENT)
    await loop.start()
    await loop.pause_polls()
    assert loop.polls_paused is True

    await loop.resume_polls()

    assert loop.polls_paused is False
    assert loop._mailbox_poll_task is None
    assert loop._task_poll_task is None

    await loop.stop()


@pytest.mark.asyncio
@pytest.mark.level0
async def test_stop_consumes_sentinel_and_leaves_queue_clean():
    """A normal stop consumes its sentinel; nothing is left in the queue.

    Guards the happy path of the sentinel lifecycle: ``stop()`` waits for
    the loop to exit, and the loop only exits after consuming the
    sentinel, so the queue must be empty afterwards. A leftover here
    would poison the next ``start()``.
    """
    woke: list[CoordinationEvent] = []

    async def on_wake(event: CoordinationEvent) -> None:
        woke.append(event)

    loop = EventBus(role=TeamRole.LEADER)
    await loop.start(wake_callback=on_wake)
    await loop.enqueue(EventMessage(event_type=TeamEvent.MESSAGE, payload={}))
    await asyncio.sleep(0.05)
    await loop.stop()

    assert loop._loop_task is None
    assert loop._event_queue.empty()
    assert [e.event_type for e in woke] == [TeamEvent.MESSAGE]


@pytest.mark.asyncio
@pytest.mark.level1
async def test_stale_sentinel_does_not_kill_restarted_loop(monkeypatch):
    """A stale SHUTDOWN sentinel must not kill the next loop.

    Race window 1: ``stop()`` flips ``_running`` to False before putting
    the sentinel, so the loop can exit through its get-timeout path
    first and the sentinel lands in a queue nobody serves. The next
    ``start()`` must not treat that leftover as its own shutdown signal
    (the "born dead" zombie bus of the pause -> resume second-round
    stall). Reproduced deterministically by replaying the window-1
    state sequence instead of relying on timing luck.
    """
    monkeypatch.setattr(
        "openjiuwen.agent_teams.agent.coordination.event_bus.EVENT_BUS_GET_TIMEOUT_SECONDS",
        0.05,
    )
    woke: list[CoordinationEvent] = []

    async def on_wake(event: CoordinationEvent) -> None:
        woke.append(event)

    loop = EventBus(
        role=TeamRole.LEADER,
        mailbox_poll_interval=999.0,
        task_poll_interval=999.0,
    )
    await loop.start(wake_callback=on_wake)
    await asyncio.sleep(0.12)  # loop alive, idle inside the get timeout

    # Window 1 replay: _running flips first, the loop exits through the
    # timeout path, and only then does the late sentinel land.
    loop._running = False
    await asyncio.sleep(0.12)
    await loop._event_queue.put(
        InnerEventMessage(
            event_type=InnerEventType.SHUTDOWN,
            payload={"generation": loop._generation},
        ),
    )
    loop._loop_task = None

    # Resume: the fresh generation must keep serving events.
    await loop.start(wake_callback=on_wake)
    assert loop.is_running
    await loop.enqueue(EventMessage(event_type=TeamEvent.MESSAGE, payload={"content": "hi"}))
    await asyncio.sleep(0.05)

    assert [e.event_type for e in woke] == [TeamEvent.MESSAGE]
    # The skipped sentinel must still be task_done()'d — join() would
    # hang forever on an unbalanced queue count.
    await asyncio.wait_for(loop._event_queue.join(), timeout=1.0)

    await loop.stop()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_stop_timeout_leftover_sentinel_survives_restart(monkeypatch):
    """A sentinel stranded by the stop-timeout cancel must not kill the next loop.

    Race window 2: the loop is stuck in a long wake callback, so
    ``stop()`` times out on ``wait_for(loop_task, ...)`` and cancels it
    with the sentinel still queued. The next ``start()`` must serve
    events queued behind that leftover.
    """
    monkeypatch.setattr(
        "openjiuwen.agent_teams.agent.coordination.event_bus.EVENT_BUS_STOP_TIMEOUT_SECONDS",
        0.2,
    )
    release = asyncio.Event()
    woke: list[CoordinationEvent] = []

    async def blocking_wake(event: CoordinationEvent) -> None:
        woke.append(event)
        await release.wait()

    async def free_wake(event: CoordinationEvent) -> None:
        woke.append(event)

    loop = EventBus(
        role=TeamRole.LEADER,
        mailbox_poll_interval=999.0,
        task_poll_interval=999.0,
    )
    await loop.start(wake_callback=blocking_wake)
    await loop.enqueue(EventMessage(event_type=TeamEvent.MESSAGE, payload={}))
    await asyncio.sleep(0.05)  # loop picked the event, stuck in callback

    await loop.stop()  # times out, cancels the loop, sentinel stranded
    release.set()  # release the (cancelled) callback wait
    assert not loop.is_running

    await loop.start(wake_callback=free_wake)
    assert loop.is_running
    await loop.enqueue(EventMessage(event_type=TeamEvent.BROADCAST, payload={}))
    await asyncio.sleep(0.05)

    assert [e.event_type for e in woke] == [TeamEvent.MESSAGE, TeamEvent.BROADCAST]

    await loop.stop()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_busy_loop_stop_strands_sentinel_for_next_start():
    """A real stop() while the loop is busy in a callback strands the sentinel.

    The #7655 field path: pause hits while a callback is still in flight.
    ``stop()`` queues the sentinel behind the busy loop, the callback
    finishes, and the loop exits via the ``while`` condition without ever
    reading the sentinel — deterministically, no timing race involved.
    The next ``start()`` must skip that leftover and serve new events.
    """
    release = asyncio.Event()
    woke: list[CoordinationEvent] = []

    async def blocking_wake(event: CoordinationEvent) -> None:
        woke.append(event)
        await release.wait()

    async def free_wake(event: CoordinationEvent) -> None:
        woke.append(event)

    loop = EventBus(
        role=TeamRole.LEADER,
        mailbox_poll_interval=999.0,
        task_poll_interval=999.0,
    )
    await loop.start(wake_callback=blocking_wake)
    await loop.enqueue(EventMessage(event_type=TeamEvent.MESSAGE, payload={}))
    await asyncio.sleep(0.05)  # the loop is busy inside the callback

    stop_task = asyncio.ensure_future(loop.stop())
    # Wait until stop() has queued the sentinel (it then blocks inside
    # wait_for(loop_task) because the loop is still busy).
    while loop._event_queue.empty():
        await asyncio.sleep(0.01)
    release.set()  # callback returns; loop exits via the while condition
    await stop_task

    assert not loop.is_running
    assert not loop._event_queue.empty()  # the stranded sentinel is still queued

    await loop.start(wake_callback=free_wake)
    assert loop.is_running
    await loop.enqueue(EventMessage(event_type=TeamEvent.BROADCAST, payload={}))
    await asyncio.sleep(0.05)

    assert [e.event_type for e in woke] == [TeamEvent.MESSAGE, TeamEvent.BROADCAST]

    await loop.stop()


@pytest.mark.asyncio
@pytest.mark.level1
async def test_concurrent_start_during_stop_does_not_kill_new_loop(monkeypatch):
    """A start() interleaved mid-stop must not arm the sentinel for the new loop.

    stop() flips ``_running`` to False before its first await, so a
    concurrent start() is admitted while stop() is suspended queueing
    the sentinel. Without the entry snapshot the sentinel is sampled
    AFTER that start() bumped the generation: it carries the NEW
    generation, and the restarted loop — the only available consumer
    while the old one is stuck in a callback — honors it and dies,
    recreating the born-dead zombie. On top of that, stop()'s
    unconditional cleanup then wipes the new loop task reference.
    """
    monkeypatch.setattr(
        "openjiuwen.agent_teams.agent.coordination.event_bus.EVENT_BUS_STOP_TIMEOUT_SECONDS",
        0.3,
    )
    # Never released: the old loop must stay stuck inside its callback,
    # so the restarted loop is the only consumer that can take the
    # sentinel (the finding's exact scenario).
    stuck = asyncio.Event()
    old_woke: list[CoordinationEvent] = []
    new_woke: list[CoordinationEvent] = []

    async def stuck_wake(event: CoordinationEvent) -> None:
        old_woke.append(event)
        await stuck.wait()

    async def free_wake(event: CoordinationEvent) -> None:
        new_woke.append(event)

    loop = EventBus(
        role=TeamRole.LEADER,
        mailbox_poll_interval=999.0,
        task_poll_interval=999.0,
    )
    await loop.start(wake_callback=stuck_wake)
    await loop.enqueue(EventMessage(event_type=TeamEvent.MESSAGE, payload={}))
    await asyncio.sleep(0.05)  # the old loop is busy inside the callback

    original_put = loop._event_queue.put
    interleaved = {"done": False}

    async def interleaved_put(event: CoordinationEvent) -> None:
        # The sentinel write is where the unfixed stop() samples the
        # generation: run a concurrent start() right before it lands.
        # One-shot only — the teardown stop's sentinel must go through
        # unpatched.
        if (
            not interleaved["done"]
            and isinstance(event, InnerEventMessage)
            and event.event_type == InnerEventType.SHUTDOWN
        ):
            interleaved["done"] = True
            await loop.start(wake_callback=free_wake)
        await original_put(event)

    monkeypatch.setattr(loop._event_queue, "put", interleaved_put)

    await loop.stop()  # times out on the stuck old loop, cancels it

    assert loop.is_running  # the interleaved start()'s loop must have survived
    await loop.enqueue(EventMessage(event_type=TeamEvent.BROADCAST, payload={}))
    await asyncio.sleep(0.05)

    assert [e.event_type for e in old_woke] == [TeamEvent.MESSAGE]
    assert [e.event_type for e in new_woke] == [TeamEvent.BROADCAST]

    # The new loop task must still be tracked (reference not wiped by
    # the stop cleanup) so the teardown stop can shut it down.
    assert loop._loop_task is not None
    assert loop._mailbox_poll_task is not None
    assert loop._task_poll_task is not None

    await loop.stop()
    assert not loop.is_running


@pytest.mark.asyncio
@pytest.mark.level1
async def test_callback_cancel_leak_does_not_kill_loop():
    """A CancelledError leaking from the callback must not kill the loop.

    The loop task itself is NOT cancelled here — only an inner future the
    callback awaited got cancelled. Without the distinction the error
    escapes ``except Exception`` (CancelledError derives from
    BaseException), the loop dies with ``is_running`` still True, and
    later events queue up behind a dead consumer — the same zombie as a
    stranded sentinel, via an independent path.
    """
    woke: list[CoordinationEvent] = []

    async def leaky_wake(event: CoordinationEvent) -> None:
        woke.append(event)
        if isinstance(event, EventMessage) and event.payload.get("leak"):
            inner = asyncio.ensure_future(asyncio.sleep(10))
            await asyncio.sleep(0)
            inner.cancel()
            await inner  # raises CancelledError into the callback

    loop = EventBus(
        role=TeamRole.LEADER,
        mailbox_poll_interval=999.0,
        task_poll_interval=999.0,
    )
    await loop.start(wake_callback=leaky_wake)
    await loop.enqueue(EventMessage(event_type=TeamEvent.MESSAGE, payload={"leak": True}))
    await asyncio.sleep(0.05)

    assert loop.is_running  # the bus must still be alive after the leak
    await loop.enqueue(EventMessage(event_type=TeamEvent.BROADCAST, payload={}))
    await asyncio.sleep(0.05)

    assert [e.event_type for e in woke] == [TeamEvent.MESSAGE, TeamEvent.BROADCAST]

    await loop.stop()
