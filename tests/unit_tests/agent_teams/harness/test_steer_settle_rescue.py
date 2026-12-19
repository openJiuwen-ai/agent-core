# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""NativeHarness round settle: late steers are rescued, not stranded.

A steer that lands after the ReAct loop's final queue check but before the
round settles has no next model call to deliver it — the mailbox already
marked it read, so nothing would ever re-deliver it. The settle path now
drains the shared steering queue into the follow-up admission, mirroring
what ``_drain_pending_follow_ups`` has always done for the other queue
(a team relay would otherwise stall forever with the baton consumed but
never delivered to a model call).

Covered shapes:
- the rescue itself: a stranded steer drives exactly one follow-up round;
- pause: steers queued under a cooperative pause stay in the shared queue
  for the round ``resume()`` continues — the rescue must not fire there;
- the PAUSING window: a send that used to fall through ``_on_send``'s
  branch table (acked, then silently dropped) is queued as a follow-up;
- graceful abort: a stranded steer is dropped together with follow-ups.
"""
from __future__ import annotations

import asyncio

import pytest

from openjiuwen.core.common.run_context import RunContext
from openjiuwen.core.runner import Runner
from openjiuwen.core.single_agent.rail.base import SteeringInput
from openjiuwen.agent_teams.harness import HarnessState, NativeHarness
from tests.unit_tests.agent_teams.harness.fixtures import (
    drain_outputs,
    make_spec,
    start_harness,
    wait_completed_iterations,
    wait_for_state,
    wait_invoke_running,
    wait_tool_running,
)


def _steering_queue(harness: NativeHarness):
    """The shared LoopQueues.steering the supervisor and inner loop share."""
    handler = harness.event_handler
    assert handler is not None
    return handler.interaction_queues.steering


@pytest.mark.asyncio
async def test_late_steer_after_final_check_drives_follow_up_round() -> None:
    """A steer that misses the round's last drain is rescued into a follow-up.

    The fake drains ``_steering_queue`` only at its ``invoke`` entry, so a
    steer arriving inside the model-call window is exactly the stranded
    shape: queued, but no later model call of this round consumes it.
    """
    await Runner.start()
    try:
        harness = NativeHarness(make_spec())
        fake = await start_harness(harness, sleep_seconds=0.2)
        collected: list = []
        consumer = asyncio.create_task(drain_outputs(harness, collected))
        try:
            await harness.send("first")
            await wait_invoke_running(fake)  # inside the model-call window
            # RUNNING + immediate=True: the supervisor steers into the shared
            # queue — the same delivery path the mailbox takes when a peer
            # message lands while this member's round is still running.
            await harness.send("late baton", immediate=True)
            assert _steering_queue(harness).qsize() == 1

            # Round 1 settles with the baton unconsumed; the rescue must hand
            # it to the follow-up admission so a second round starts.
            assert await wait_for_state(harness, HarnessState.IDLE)

            assert len(fake.invocations) == 2
            second = fake.invocations[1]
            assert second["query"] == "late baton"
            # The rescue drained the shared queue: the follow-up round admits
            # the baton via its query, never a second time via steering.
            assert fake.seen_steers == []
            assert _steering_queue(harness).qsize() == 0
        finally:
            await harness.stop()
            await consumer
    finally:
        await Runner.stop()


@pytest.mark.asyncio
async def test_rescued_steer_keeps_run_context() -> None:
    """The rescue preserves the steer's run context on the follow-up round."""
    await Runner.start()
    try:
        harness = NativeHarness(make_spec())
        fake = await start_harness(harness, sleep_seconds=0.2)
        collected: list = []
        consumer = asyncio.create_task(drain_outputs(harness, collected))
        try:
            context = RunContext(session_id="baton-context")
            await harness.send("first")
            await wait_invoke_running(fake)
            await harness.send("late baton", immediate=True, run_context=context)

            assert await wait_for_state(harness, HarnessState.IDLE)
            assert len(fake.invocations) == 2
            # Value equality, not identity: the task-loop copies the context
            # into task metadata on the way through; the rescue's job is to
            # carry its fields, not the same object.
            assert fake.invocations[1]["run_context"] == context
        finally:
            await harness.stop()
            await consumer
    finally:
        await Runner.stop()


@pytest.mark.asyncio
async def test_pause_settle_keeps_stranded_steers_for_resume() -> None:
    """The cooperative-pause settle returns before the rescue: steers stay queued.

    A steer already stranded when the user pauses must remain in the shared
    queue — the round ``resume()`` continues consumes it at its first model
    call, exactly as before the rescue was introduced.
    """
    await Runner.start()
    try:
        harness = NativeHarness(make_spec())
        fake = await start_harness(
            harness,
            iterations=2,
            emit_tools=True,
            tool_sleep_seconds=0.2,
        )
        collected: list = []
        consumer = asyncio.create_task(drain_outputs(harness, collected))
        try:
            await harness.send("first")
            assert await wait_completed_iterations(fake, 1)
            await wait_tool_running(fake)  # iteration 1 in its tool window

            # RUNNING: the baton strands in the shared queue (the fake drains
            # only at invoke entry, which has already passed).
            await harness.send("baton under pause", immediate=True)
            assert _steering_queue(harness).qsize() == 1

            # Tool-phase pause takes the cooperative path: the round settles
            # at the next boundary. The pause branch returns before the
            # rescue, so the baton must survive into PAUSED.
            await harness.pause()
            assert harness.state is HarnessState.PAUSED
            assert _steering_queue(harness).qsize() == 1

            # The continuation round drains the shared queue at its entry: the
            # baton is consumed exactly once, by the resumed round itself.
            await harness.resume()
            assert await wait_for_state(harness, HarnessState.IDLE)
            assert fake.seen_steers == ["baton under pause"]
            assert _steering_queue(harness).qsize() == 0
            assert len(fake.invocations) == 2  # original + resumed, no extra
        finally:
            await harness.stop()
            await consumer
    finally:
        await Runner.stop()


@pytest.mark.asyncio
async def test_pausing_window_send_is_queued_not_dropped() -> None:
    """A send during PAUSING is queued for after the resume, not silently lost.

    ``_on_send``'s branch table used to have no PAUSING case: the message was
    acked yet went nowhere (mailbox marked it read — the same three-way loss
    as the stranded steer). It is now deferred, and the settle after the
    resumed round admits it as a follow-up.
    """
    await Runner.start()
    try:
        harness = NativeHarness(make_spec())
        fake = await start_harness(
            harness,
            iterations=2,
            emit_tools=True,
            tool_sleep_seconds=0.2,
        )
        collected: list = []
        consumer = asyncio.create_task(drain_outputs(harness, collected))
        try:
            await harness.send("first")
            assert await wait_completed_iterations(fake, 1)
            await wait_tool_running(fake)

            # The tool-phase pause is in flight (PAUSING) while the tool runs.
            pause_task = asyncio.create_task(harness.pause())
            await asyncio.sleep(0.05)  # let _on_pause transition to PAUSING

            # Not steerable: the user asked to stop this round. Deferred, and
            # the ack still resolves (the caller sees a real delivery).
            await harness.send("during pausing", immediate=True)

            await pause_task
            assert harness.state is HarnessState.PAUSED

            await harness.resume()
            # The resumed round finishes, its settle admits the deferred
            # message as a follow-up round.
            assert await wait_for_state(harness, HarnessState.IDLE)
            assert len(fake.invocations) == 3
            assert fake.invocations[2]["query"] == "during pausing"
            assert fake.seen_steers == []
        finally:
            await harness.stop()
            await consumer
    finally:
        await Runner.stop()


@pytest.mark.asyncio
async def test_graceful_abort_drops_stranded_steers() -> None:
    """A graceful abort drops a stranded steer together with the follow-ups.

    The user asked to stop: an unconsumed steer must not drive a later round.
    The harness stays healthy afterwards — a fresh send starts normally.
    """
    await Runner.start()
    try:
        harness = NativeHarness(make_spec())
        fake = await start_harness(harness, sleep_seconds=0.2)
        collected: list = []
        consumer = asyncio.create_task(drain_outputs(harness, collected))
        try:
            await harness.send("first")
            await wait_invoke_running(fake)
            await harness.send("baton to drop", immediate=True)
            assert _steering_queue(harness).qsize() == 1

            await harness.abort(immediate=False)
            assert await wait_for_state(harness, HarnessState.IDLE)

            # The stranded steer was discarded, not rescued.
            assert _steering_queue(harness).qsize() == 0
            assert len(fake.invocations) == 1

            # The harness accepts fresh work right after the abort.
            await harness.send("after abort")
            assert await wait_for_state(harness, HarnessState.IDLE)
            assert len(fake.invocations) == 2
            assert fake.invocations[1]["query"] == "after abort"
        finally:
            await harness.stop()
            await consumer
    finally:
        await Runner.stop()


@pytest.mark.asyncio
async def test_direct_queue_strand_rescued_by_settle() -> None:
    """White-box twin of the first test: push straight to the shared queue.

    Bypasses the send/ack path to pin the settle contract itself — whatever
    left a message in the shared steering queue, the settle hands it over.
    """
    await Runner.start()
    try:
        harness = NativeHarness(make_spec())
        fake = await start_harness(harness, sleep_seconds=0.2)
        collected: list = []
        consumer = asyncio.create_task(drain_outputs(harness, collected))
        try:
            await harness.send("first")
            await wait_invoke_running(fake)
            harness.event_handler.interaction_queues.push_steer(
                SteeringInput(content="stranded baton")
            )

            assert await wait_for_state(harness, HarnessState.IDLE)
            assert len(fake.invocations) == 2
            assert fake.invocations[1]["query"] == "stranded baton"
            assert _steering_queue(harness).qsize() == 0
        finally:
            await harness.stop()
            await consumer
    finally:
        await Runner.stop()
