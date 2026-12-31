# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

import asyncio
import logging
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any, Final, Optional

import anyio

from openjiuwen.core.common.exception.errors import RunnerTermination, build_error
from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.logging import logger
from openjiuwen.core.common.background_tasks import BackgroundTask, create_background_task
from openjiuwen.core.runner.drunner.dmessage_queue.message import DmqResponseMessage, ResultType

# Max queue size per collector
MAX_QUEUE_SIZE = 10000
# Default collector lifetime when ttl is omitted (kept for backward compatibility).
DEFAULT_TTL = 30.0


class _UnlimitedTTL:
    """Sentinel for an explicitly unbounded wait (caller passed timeout=0)."""


UNLIMITED_TTL: Final = _UnlimitedTTL()


class CancelReason(str, Enum):
    """Cancellation reason: used to distinguish exception types after awakening"""
    RUNNER_STOPPED = "runner_stopped"  # Runner/Adapter actively stopped (should throw RUNNER_STOPPED)
    TTL_EXPIRE = "ttl_expire"  # TTL expired (should throw TimeoutError)
    QUEUE_FULL = "queue_full"  # Queue full (should throw CancelledError)
    FINISH = "finish"  # Normal completion, no need to wake up


@dataclass(frozen=True)
class CancelEvent:
    reason: CancelReason
    info: Optional[str] = None


class ResponseCollector:
    """Responsible for collecting responses for specified requests, and supports cancellation and timeout"""

    def __init__(self, message_id: str, receiver_id: str, request_id: str = None,
                 ttl: float | _UnlimitedTTL | None = DEFAULT_TTL, idle_ttl: bool = False):
        self.message_id = message_id
        self.receiver_id = receiver_id
        self.request_id = request_id
        # None / 0 / UNLIMITED_TTL mean unbounded (no TTL expiry task);
        # omitting ttl still defaults to DEFAULT_TTL via the signature.
        self.ttl: Optional[float] = (
            None if ttl is UNLIMITED_TTL or ttl is None or ttl == 0 else float(ttl)
        )
        # Stream calls use idle-time TTL (matching per-chunk anyio.fail_after),
        # while invoke calls keep total-duration TTL.
        self._idle_ttl = idle_ttl
        self.queue: asyncio.Queue[DmqResponseMessage | CancelEvent] = asyncio.Queue(maxsize=MAX_QUEUE_SIZE)

        self._cancelled = False
        self._expired = False
        self._last_activity = time.monotonic()
        # Wakes the TTL task whenever producer activity refreshes _last_activity
        # or the consumer changes waiting/processing state.
        self._activity_event = asyncio.Event()
        # True only while _take_message() is blocked awaiting the next item.
        # While False (buffered data or consumer busy processing), the idle
        # deadline is paused so slow consumers never lose in-flight responses.
        self._consumer_waiting = False

        # Start TTL expiration task
        self._expire_task: BackgroundTask | None = None

    async def start(self) -> None:
        """Start collector lifecycle tasks."""
        if self._expire_task is not None or self.ttl is None:
            return

        self._expire_task = await create_background_task(
            self._expire_after_ttl(),
            name=f"response_collector_expire:{self.message_id}",
            group="runner.dmq.response_collector",
        )

    def is_cancelled(self) -> bool:
        return self._cancelled

    def is_expired(self) -> bool:
        return self._expired

    def is_active(self) -> bool:
        return not (self._cancelled or self._expired)

    async def _expire_after_ttl(self):
        """Mark as expired after `ttl` seconds.

        With `idle_ttl=True` (stream calls), the timer resets on every incoming
        message (producer supply), matching the server-side idle timer so a slow
        consumer never loses buffered responses to a false timeout. With
        `idle_ttl=False` (invoke calls), `ttl` remains a total-duration limit.
        """
        if self.ttl is None:
            return
        try:
            while True:
                # Idle TTL counts time only while the consumer is blocked
                # awaiting data with an empty queue. Buffered responses or
                # consumer processing time never trigger a false expiry.
                if self._idle_ttl and (
                    not self._consumer_waiting or not self.queue.empty()
                ):
                    self._activity_event.clear()
                    await self._activity_event.wait()
                    continue
                remaining = self.ttl - (time.monotonic() - self._last_activity)
                if remaining <= 0:
                    if not self._cancelled:
                        self._expired = True
                        await self._cleanup_queue()
                        suffix = " idle" if self._idle_ttl else ""
                        logger.warning(f"[Collector:{self.message_id}] expired after {self.ttl:.1f}s{suffix}")
                        # Wake up blocked waiting requests
                        self._wake_waiters(CancelEvent(CancelReason.TTL_EXPIRE))
                    return
                self._activity_event.clear()
                try:
                    await asyncio.wait_for(self._activity_event.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    pass
        except asyncio.CancelledError:
            # Actively closed, not recorded as expired
            return

    async def put_message(self, msg: DmqResponseMessage):
        """Receive message from replyTopic"""
        if not self.is_active():
            logger.warning(f"[Collector:{self.message_id}] inactive, discard message")
            return

        if self.queue.full():
            logger.warning(f"[Collector:{self.message_id}] queue full({MAX_QUEUE_SIZE}), auto-cancelled")
            await self.close(reason=CancelReason.QUEUE_FULL)
            return

        await self.queue.put(msg)
        if self._idle_ttl and self.ttl is not None:
            self._last_activity = time.monotonic()
            self._activity_event.set()

    async def _take_message(self) -> DmqResponseMessage | CancelEvent:
        """Take one message; track waiting/processing state around the get."""
        self._consumer_waiting = True
        if self._idle_ttl and self.ttl is not None:
            # Start the idle clock when the consumer actually begins waiting,
            # not when it finishes processing the previous message. Also wake
            # the TTL task: it may be parked in _activity_event.wait() while
            # the consumer was busy, so it must re-evaluate the new deadline.
            self._last_activity = time.monotonic()
            self._activity_event.set()
        try:
            msg = await self.queue.get()
        finally:
            self._consumer_waiting = False
        if self._idle_ttl and self.ttl is not None:
            self._last_activity = time.monotonic()
        self._activity_event.set()
        return msg

    async def result(self, timeout: Optional[float] = None) -> Any:
        timeout = timeout or self.ttl

        if self._cancelled:
            raise asyncio.CancelledError(f"Collector({self.message_id}) was cancelled before request send")
        if self._expired:
            raise TimeoutError(f"Collector({self.message_id}) expired")
        try:
            with anyio.fail_after(timeout):
                msg = await self._take_message()
            await self.check_message(msg)

            return msg.payload
        except TimeoutError:
            self._expired = True
            logger.warning(f"[Collector:{self.message_id}] result timeout ({timeout:.1f}s)" if timeout is not None
                           else f"[Collector:{self.message_id}] result timeout")
            raise TimeoutError(f"Collector({self.message_id}) timeout waiting for result")
        except Exception as e:
            raise e
        finally:
            await self.close(reason=CancelReason.FINISH)

    async def stream(self, timeout: Optional[float] = None):
        """Stream results"""
        timeout = timeout or self.ttl
        try:
            while True:
                with anyio.fail_after(timeout):
                    msg = await self._take_message()
                logger.debug("[Collector:%s] stream get message %s", self.message_id, msg)
                await self.check_message(msg)
                if msg.last_chunk:
                    # Last message is MQ empty marker, do not return
                    break
                yield msg.payload
        except TimeoutError:
            self._expired = True
            logger.warning(f"[Collector:{self.message_id}] stream timeout ({timeout:.1f}s)" if timeout is not None
                           else f"[Collector:{self.message_id}] stream timeout")
            raise TimeoutError(f"Collector({self.message_id}) stream timeout")
        except Exception as e:
            raise e
        finally:
            await self.close(reason=CancelReason.FINISH)

    async def check_message(self, msg: DmqResponseMessage | CancelEvent):
        if isinstance(msg, CancelEvent):
            logging.info(f"[Collector:{self.message_id}] rev CancelEvent stream cancelled by {msg.reason}")
            if msg.reason == CancelReason.TTL_EXPIRE:
                # TTL expired → throw TimeoutError
                raise TimeoutError(f"Collector({self.message_id}) timeout")
            elif msg.reason == CancelReason.QUEUE_FULL:
                # Message queue full but not retrieved, client probably doesn't need it
                raise asyncio.CancelledError(f"Collector({self.message_id}) queue full")
            else:
                raise RunnerTermination(reason=f"Collector({self.message_id}) was cancelled",
                                        status=StatusCode.RUNNER_TERMINATION_ERROR)
        if msg.result_type == ResultType.ERROR:
            # Remote error codes encapsulated in error message
            raise build_error(StatusCode.REMOTE_AGENT_RESPONSE_PROCESS_ERROR, message_id=self.message_id,
                              process_id=self.receiver_id,
                              error_code=msg.error_code, error_msg=msg.error_msg)

    async def close(self, reason: CancelReason = CancelReason.RUNNER_STOPPED):
        """Active cancellation (including queue full, system shutdown)"""
        if self._cancelled:
            return

        self._cancelled = True
        if self._expire_task:
            await self._expire_task.cancel(reason="response_collector_closed")
            self._expire_task = None

        await self._cleanup_queue()
        if reason != CancelReason.FINISH:
            self._wake_waiters(CancelEvent(reason))
            logger.info(f"[Collector:{self.message_id}] cancelled by close({reason})")
        logger.info(f"[Collector:{self.message_id}] cancelled by finished")

    async def _cleanup_queue(self):
        """清空队列"""
        while not self.queue.empty():
            try:
                self.queue.get_nowait()
            except Exception:
                break

    def _wake_waiters(self, cancel_event: CancelEvent):
        """往队列放入取消信号以唤醒result/stream接口"""
        try:
            self.queue.put_nowait(cancel_event)
        except asyncio.QueueFull:
            pass

