import asyncio
from types import SimpleNamespace as NS

import pytest

from openjiuwen.core.events.builtins.event_types.output_checkpoint import CURRENT
from openjiuwen.core.single_agent.model_output import recovery
from openjiuwen.core.single_agent.model_output.checkpoint import Subscription
from openjiuwen.core.single_agent.model_output.controller import ModelOutputController


class Bus:
    def __init__(self, mode):
        self.mode = mode
        self.calls = []
        self.drained = asyncio.Event()
        self.started = asyncio.Event()
        self.go = asyncio.Event()

    async def trigger(self, event, session, trigger_context):
        inv = CURRENT.get()
        assert inv is trigger_context
        inv.authorized = lambda: True
        req = inv.service
        d = event.event_input
        self.calls.append(d)
        if d.phase == "scan":
            if self.mode != "observe":
                await req.hold("reasoning", {"start": 2})
            req.schedule("reasoning", background=True, state={"last": d.end})
            if self.mode == "skip":
                return
        else:
            if self.mode == "observe":
                assert (await req.hold("reasoning", {"start": 2})).status == "active"
            self.started.set()
            if self.mode in ("expire", "revoke", "cancel"):
                await self.go.wait()
            if self.mode == "stop":
                req.read(d.snapshot_id, d.channel, True)
                req.stop("reasoning", 2, "test", {"start": 2}, None)
            if self.mode == "observe":
                req.schedule("reasoning", completed_state={"end": d.end})
        inv.arrivals += 1
        inv.returned = True


def setup(mode, stream=True):
    frames = []
    bus = Bus(mode)

    async def write(frame):
        frames.append((frame.index, frame.payload["content"]))
        if len(frames) == 3:
            bus.drained.set()

    ctx = NS(extra={"_streaming": stream}, session=NS(write_stream=write))
    sub = Subscription("one", ("reasoning",), 4, 10, 20, True, 2, asyncio.Event())
    limits = NS(scan=1, background=0.15, finish=0.25, buffer_bytes=1 if mode == "overflow" else 100)
    return ModelOutputController(bus, ctx, None, None, [sub], limits), frames


def chunk():
    return NS(content="answer", reasoning_content="1234", tool_calls=[])


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["stop", "normal", "skip", "expire", "overflow", "revoke", "observe"])
async def test_per_channel_order_while_upstream_idle(mode):
    ctrl, frames = setup(mode)

    async def source():
        yield chunk()
        if mode == "revoke":
            await ctrl.bus.started.wait()
            ctrl.lanes[0].sub.revoked.set()
        if mode == "stop":
            await asyncio.Event().wait()
        if mode in ("normal", "expire", "revoke"):
            await ctrl.bus.drained.wait()
        if mode == "observe":
            await ctrl.bus.started.wait()

    async with asyncio.timeout(2), ctrl:
        async for part in ctrl.wrap_stream(source()):
            await ctrl.ctx.extra["_stream_chunk_inspectors"][-1](ctrl.ctx, part)
            await ctrl.writer.write(part)
    if mode == "skip":
        assert frames == [(0, "1234"), (1, "answer")]
    elif mode == "stop":
        assert frames == [(0, "12"), (1, "answer")] and ctrl.stop.cut == 2
    elif mode == "observe":
        assert frames == [(0, "1234"), (1, "answer")]
        assert ctrl.lanes[0].result["state"] == {"end": 4}
    elif mode == "overflow":
        assert frames == [(0, "12"), (1, "34"), (2, "answer")]
    else:
        assert frames == [(0, "12"), (1, "answer"), (2, "34")]
    assert not ctrl.tasks and "_stream_chunk_inspectors" not in ctrl.ctx.extra


@pytest.mark.asyncio
async def test_nonstream_once_and_bounded_recovery():
    ctrl, frames = setup("stop", False)
    msg = chunk()
    msg.content = ""
    async with ctrl:
        await ctrl.inspect_chunk(ctrl.ctx, msg)
        await ctrl.finish()
        ctrl.finalize_message(msg)
    assert msg.reasoning_content == "12" and not frames
    assert [d.phase for d in ctrl.bus.calls] == ["scan", "background"]
    for n in range(3):
        ctrl.ctx.extra[recovery.COUNT] = n
        ctrl.ctx.extra[recovery.DECISION] = ctrl.stop
        assert recovery.decide(ctrl.ctx, msg, True) == (recovery.DEFAULT_HINT if n < 2 else recovery.EXHAUSTED)
        assert recovery.decide(ctrl.ctx, msg, True) is None


@pytest.mark.asyncio
async def test_cancel_never_drains_held_text():
    ctrl, frames = setup("cancel")
    async with ctrl:
        await ctrl.inspect_chunk(ctrl.ctx, chunk())
        await ctrl.writer.write(chunk())
        await ctrl.bus.started.wait()
    assert frames == [(0, "12"), (1, "answer")] and not ctrl.tasks
