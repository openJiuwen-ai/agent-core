"""Optional attempt-local stream controller. No policy or model classifier lives here."""

import asyncio
from collections import deque
from contextvars import Context
from uuid import uuid4

from openjiuwen.core.foundation.llm.utils.stream_closing import closing_quietly

from .buffer import OutputWriter
from .checkpoint import Ack, Request, Window
from .recovery import DECISION, Stop


class Lane:
    def __init__(self, controller, sub, channel):
        self.controller, self.sub, self.name = controller, sub, channel
        self.next_at = sub.start
        self.end = self.last_scan = 0
        self.text = deque(maxlen=sub.history)
        self.job = self.task = self.state = self.result = None

    @property
    def owner(self):
        return self.controller.writer.owners.get(self.name)

    def window(self):
        return Window(
            "".join(self.text), self.end - len(self.text), self.end, self.controller.writer.committed[self.name]
        )

    def cancel(self):
        if self.task:
            self.job.active = False
            self.task.cancel()
            self.task = self.job = None

    async def inspect(self, text="", final=False):
        if self.sub.revoked.is_set():
            return
        if text:
            self.text.extend(text[-self.sub.history :])
            self.end += len(text)
        if final:
            if not self.sub.final or self.end < self.sub.start or self.end == self.last_scan:
                return
        elif not self.controller.streaming or self.end < self.next_at:
            return
        self.last_scan = self.end
        self.next_at = self.end + self.sub.interval
        req = Request(self, final)
        if not await req.dispatch(self.controller.limits.scan) or not req.plan:
            return
        at, state, background, _ = req.plan
        if at is not None:
            self.next_at = at
        if state is not None:
            self.state = state
            self.result = None
        if (
            not background
            or self.owner
            or (req.hold_at is None and (self.job or (final and self.controller.streaming)))
        ):
            return
        self.cancel()
        self.job = Request(self, final, req)
        if req.hold_at is not None:
            self.controller.writer.hold(self.job, req.hold_at)
        coro = self.job.dispatch(self.controller.limits.background)
        try:
            self.task = self.controller.spawn(coro)
        except Exception:
            coro.close()
            if self.owner is self.job:
                await self.controller.writer.release(self.name)
            self.job = None

    async def poll(self):
        job = self.job
        if not job:
            return
        writer = self.controller.writer
        if self.sub.revoked.is_set() or (job.inv and job.inv.authorized and not job.inv.live()):
            self.cancel()
            if self.owner is job:
                await writer.release(self.name)
            return
        if not self.task.done():
            if job.waiting and not job.waiting.done():
                if self.owner is None:
                    writer.hold(job, writer.committed[self.name])
                    job.waiting.set_result(Ack("active", self.held_at))
                else:
                    job.waiting.set_result(Ack("rejected"))
            return
        ok = not self.task.cancelled() and self.task.result() and job.inv.live()
        self.task = self.job = None
        if ok and job.completed is not None:
            self.result = {"job_id": job.data.check_id, "state": job.completed}
        if self.owner is not job:
            return
        if ok and job.suggestion and job.verified_end == self.end:
            cut, hint = job.suggestion
            self.controller.stop = Stop(self.name, cut, hint, self.sub.continues)
            await writer.release(self.name, cut)
        else:
            await writer.release(self.name)


class ModelOutputController:
    def __init__(self, bus, ctx, llm, model, subs, limits):
        self.bus, self.ctx, self.llm, self.model = bus, ctx, llm, model
        self.limits = limits
        self.streaming = bool(ctx.extra.get("_streaming"))
        self.writer = OutputWriter(ctx, self.streaming, limits.buffer_bytes)
        self.lanes = [Lane(self, s, ch) for s in subs for ch in s.channels]
        self.wake = asyncio.Event()
        self.tasks = set()
        self.reader = None
        self.stop = None
        self.key = uuid4().hex

    @classmethod
    def open(cls, ctx, llm, model, typed=False):
        from openjiuwen.core.runner import Runner

        bus = Runner.get_extension_bus()
        provider = getattr(type(bus), "output_subscriptions", None)
        # Typed provider events may duplicate text outside the writer.
        if not provider or (typed and ctx.extra.get("_streaming")):
            return None
        try:
            subs, limits = provider(bus, ctx.session, ctx)
        except Exception:
            return None
        if not subs:
            return None
        return cls(bus, ctx, llm, model, subs, limits)

    def spawn(self, coro):
        task = asyncio.create_task(coro, context=Context())
        self.tasks.add(task)
        task.add_done_callback(self._done)
        return task

    def _done(self, task):
        self.tasks.discard(task)
        if not task.cancelled():
            task.exception()
        self.wake.set()

    async def inspect_chunk(self, ctx, chunk):
        for lane in self.lanes:
            value = chunk.reasoning_content if lane.name == "reasoning" else chunk.content
            if isinstance(value, str) and value:
                await lane.inspect(value)

    async def __aenter__(self):
        for sub in {lane.sub for lane in self.lanes}:
            self.spawn(sub.revoked.wait())
        if self.streaming:
            self.original = self.ctx.extra.get("_stream_chunk_inspectors")
            self.hook = self.inspect_chunk
            if isinstance(self.original, dict):
                self.original[self.key] = self.hook
            else:
                self.ctx.extra["_stream_chunk_inspectors"] = [*(self.original or []), self.hook]
        return self

    async def __aexit__(self, *exc):
        if self.streaming:
            hooks = self.ctx.extra.get("_stream_chunk_inspectors")
            if isinstance(hooks, dict):
                hooks.pop(self.key, None)
            elif isinstance(hooks, list) and self.hook in hooks:
                hooks.remove(self.hook)
                if hooks == list(self.original or []):
                    if self.original is None:
                        self.ctx.extra.pop("_stream_chunk_inspectors", None)
                    else:
                        self.ctx.extra["_stream_chunk_inspectors"] = self.original
        for lane in self.lanes:
            lane.cancel()
        await self._close_reader()
        for task in tuple(self.tasks):
            task.cancel()
        if self.tasks:
            await asyncio.wait(tuple(self.tasks), timeout=0.5)

    async def poll(self):
        self.wake.clear()
        for lane in self.lanes:
            await lane.poll()
            if self.stop:
                break

    async def finish(self):
        if not self.stop:
            for lane in self.lanes:
                await lane.inspect(final=True)
            deadline = asyncio.get_running_loop().time() + self.limits.finish
            while not self.stop:
                await self.poll()
                if not any(lane.job and (not self.streaming or lane.owner is lane.job) for lane in self.lanes):
                    break
                try:
                    async with asyncio.timeout_at(deadline):
                        await self.wake.wait()
                except TimeoutError:
                    break
        for lane in self.lanes:
            lane.cancel()
        for name in list(self.writer.owners):
            await self.writer.release(name)

    async def _close_reader(self):
        if self.reader is not None:
            if not self.reader.done():
                self.reader.cancel()
            await asyncio.gather(self.reader, return_exceptions=True)
            self.reader = None

    async def wrap_stream(self, stream):
        # Keep iteration and close in the same task. Some providers bind tracing
        # tokens and cancellation scopes at first yield and reset them on exit.
        demand = asyncio.Event()
        ready = asyncio.Queue(maxsize=1)

        async def pump():
            async with closing_quietly(stream):
                iterator = aiter(stream)
                while True:
                    await demand.wait()
                    demand.clear()
                    try:
                        ready.put_nowait(await anext(iterator))
                    except StopAsyncIteration:
                        return
                    self.wake.set()

        self.reader = asyncio.create_task(pump())
        self.reader.add_done_callback(lambda _: self.wake.set())
        demand.set()
        try:
            while not self.stop:
                await self.poll()
                if self.stop:
                    break
                if self.reader.done():
                    self.reader.result()
                    break
                if ready.empty():
                    await self.wake.wait()
                    continue
                yield ready.get_nowait()
                demand.set()
        finally:
            await self._close_reader()
        await self.finish()

    def trim_pending(self, message):
        for channel in self.writer.owners:
            field = "content" if channel == "content" else "reasoning_content"
            setattr(message, field, (getattr(message, field) or "")[: self.writer.committed[channel]])
            message.provider_content = None

    def finalize_message(self, message):
        if self.stop:
            self.stop.sanitize(message)
            self.ctx.extra[DECISION] = self.stop
