# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import asyncio
from typing import Any, Optional

from openjiuwen.core.common.logging import session_logger, LogEventType
from openjiuwen.core.session.stream.chunk_logging import log_stream_chunk, log_stream_summary


class AsyncStreamQueue:
    # Default timeout for each send attempt in seconds
    DEFAULT_SEND_ATTEMPT_TIMEOUT = 0.2

    # Maximum number of retries for sending data
    DEFAULT_MAX_SEND_RETRIES = 5

    # Default timeout for receiving data in seconds, -1 means no timeout
    DEFAULT_RECEIVE_TIMEOUT = -1

    # Default timeout for closing the queue in seconds
    DEFAULT_CLOSE_TIMEOUT = 5.0

    def __init__(self, maxsize: int = 0):
        if isinstance(maxsize, bool) or not isinstance(maxsize, int):
            raise TypeError("maxsize must be an integer")

        if maxsize < 0:
            raise ValueError("maxsize must be >= 0")

        self._stream_queue = asyncio.Queue(maxsize=maxsize)
        self._closed = False
        # Chunk accounting reported once by ``close``; per-chunk tracing is
        # opt-in, these keep the volume observable without it.
        self._sent_count = 0
        self._received_count = 0

    @property
    def is_closed(self) -> bool:
        return self._closed

    async def send(self,
                   data: Any,
                   attempt_timeout: float = DEFAULT_SEND_ATTEMPT_TIMEOUT,
                   max_retries: int = DEFAULT_MAX_SEND_RETRIES) -> None:
        if self._closed:
            raise RuntimeError("StreamQueue is already closed")

        for attempt in range(0, max_retries):
            try:
                async with asyncio.timeout(attempt_timeout):
                    await self._stream_queue.put(data)
                self._sent_count += 1
                log_stream_chunk(
                    "Stream data sent successfully",
                    timeout=attempt_timeout,
                    attempt=attempt + 1,
                )
                # ``put`` on a non-full queue never suspends, so without an
                # explicit yield the producer would run to completion and the
                # consumer would only drain everything afterwards. That inverts
                # the visible event order (model.completed before reply.delta)
                # for stream pipelines that record events on the consumer side.
                # ``wait_for`` used to provide this yield implicitly via its
                # inner task; ``asyncio.timeout`` does not.
                await asyncio.sleep(0)
                return
            except asyncio.TimeoutError:
                session_logger.error(
                    "Stream data send timeout",
                    event_type=LogEventType.SESSION_STREAM_ERROR,
                    metadata={"timeout": attempt_timeout, "attempt": attempt + 1}
                )
                continue

        session_logger.error(
            "Failed to send stream data after max retries",
            event_type=LogEventType.SESSION_STREAM_ERROR,
            metadata={"max_retries": max_retries, "timeout": attempt_timeout}
        )
        # Silently returning would make emit()/write() report success while
        # the chunk (or END_FRAME) was never queued; the consumer would wait
        # forever and the caller could not retry or observe the loss.
        raise TimeoutError(
            f"failed to send stream data after {max_retries} attempts "
            f"(attempt_timeout={attempt_timeout}s)"
        )

    async def receive(self, timeout: float = DEFAULT_RECEIVE_TIMEOUT) -> Optional[Any]:
        if self._closed:
            raise RuntimeError("StreamQueue is already closed")

        wait_timeout = timeout if timeout and timeout > 0 else None
        async with asyncio.timeout(wait_timeout):
            if wait_timeout is not None and not self._stream_queue.empty():
                # Preserve the timed wait's yield before taking a buffered item.
                await asyncio.sleep(0)
            stream_item = await self._stream_queue.get()
        self._stream_queue.task_done()
        self._received_count += 1
        log_stream_chunk(
            "Stream data received successfully",
            stream_item_type=type(stream_item).__name__,
        )
        return stream_item

    async def close(self, timeout: float = DEFAULT_CLOSE_TIMEOUT) -> None:
        if self._closed:
            return
        self._closed = True

        log_stream_summary(
            "StreamQueue closed",
            sent_count=self._sent_count,
            received_count=self._received_count,
        )

        try:
            async with asyncio.timeout(timeout if timeout and timeout > 0 else None):
                await self._stream_queue.join()
        except asyncio.TimeoutError:
            session_logger.error(
                "StreamQueue close timeout, force clearing queue",
                event_type=LogEventType.SESSION_STREAM_ERROR,
                metadata={"timeout": timeout}
            )
            self._force_clear()

    def _force_clear(self) -> None:
        cleared_items = 0
        while not self._stream_queue.empty():
            try:
                self._stream_queue.get_nowait()
                self._stream_queue.task_done()
                cleared_items += 1
            except (asyncio.QueueEmpty, ValueError):
                break

        unfinished = getattr(self._stream_queue, '_unfinished_tasks', 0)
        for _ in range(unfinished):
            try:
                self._stream_queue.task_done()
            except ValueError:
                break

        session_logger.info(
            "StreamQueue force cleared",
            event_type=LogEventType.SESSION_STREAM_CHUNK,
            metadata={"cleared_items": cleared_items}
        )


class StreamEmitter:
    END_FRAME = "all streaming outputs finish"

    def __init__(self):
        self._stream_queue = AsyncStreamQueue()
        self._closed = False

    @property
    def stream_queue(self) -> AsyncStreamQueue:
        return self._stream_queue

    async def emit(self, stream_data: Any) -> None:
        if self._closed:
            raise RuntimeError(
                "Can not emit data after the stream emitter is closed.")
        await self._stream_queue.send(stream_data)

    def is_closed(self) -> bool:
        return self._closed

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True

        if not self._stream_queue.is_closed:
            await self._stream_queue.send(self.END_FRAME)
