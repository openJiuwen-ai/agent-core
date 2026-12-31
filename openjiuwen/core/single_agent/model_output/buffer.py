"""Only the consumer writes frames. Background tasks never touch the session."""

from openjiuwen.core.session.stream import OutputSchema
from openjiuwen.core.single_agent.rail.base import MODEL_VISIBLE_OUTPUT_EMITTED_KEY


class OutputWriter:
    def __init__(self, ctx, streaming, byte_limit):
        self.ctx = ctx
        self.streaming = streaming
        self.limit = byte_limit
        self.index = 0
        self.committed = {"reasoning": 0, "content": 0}
        self.owners = {}
        self.pending = {}
        self.sizes = {}

    def hold(self, job, cut):
        name = job.lane.name
        self.owners[name] = job
        self.pending[name] = []
        self.sizes[name] = 0
        job.lane.held_at = max(self.committed[name], cut)

    async def emit(self, name, text):
        if not text or not self.streaming:
            return
        self.ctx.extra[MODEL_VISIBLE_OUTPUT_EMITTED_KEY] = True
        await self._frame("llm_reasoning" if name == "reasoning" else "llm_output", {"content": text})
        self.committed[name] += len(text)

    async def _frame(self, kind, payload):
        await self.ctx.session.write_stream(
            OutputSchema(type=kind, index=self.index, payload={**payload, "result_type": "answer"})
        )
        self.index += 1

    async def release(self, name, cut=None):
        self.owners.pop(name)
        self.sizes.pop(name)
        for part in self.pending.pop(name):
            if cut is not None:
                part = part[: max(0, cut - self.committed[name])]
            await self.emit(name, part)

    async def write(self, chunk):
        for name, text in (("reasoning", chunk.reasoning_content), ("content", chunk.content)):
            if not text:
                continue
            job = self.owners.get(name)
            if job is None:
                await self.emit(name, text)
                continue
            prefix = max(0, job.lane.held_at - self.committed[name])
            await self.emit(name, text[:prefix])
            tail = text[prefix:]
            if tail:
                self.sizes[name] += len(tail.encode("utf-8"))
                if self.sizes[name] > self.limit:
                    job.lane.cancel()
                    await self.release(name)
                    await self.emit(name, tail)
                else:
                    self.pending[name].append(tail)
        tools = [t.model_dump() for t in chunk.tool_calls or () if t.name or t.arguments]
        if tools:
            await self._frame("llm_output", {"tool_calls": tools})
