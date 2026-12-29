# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.

import asyncio
import time
from dataclasses import dataclass
from typing import Dict, Any, Callable, AsyncIterator, Optional

from openjiuwen.core.common.exception.errors import BaseError, RunnerTermination, build_error
from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.logging import logger
from openjiuwen.core.runner.drunner.dmessage_queue.message import DmqRequestMessage, DMessageType
from openjiuwen.core.runner.drunner.server_adapter.mq_message_utils import (build_stream_response,
                                                                            build_final_response, \
                                                                            build_batch_response, build_error_response)
from openjiuwen.core.runner.message_queue_base import MessageQueueBase, SubscriptionBase


@dataclass
class MessageTask:
    message: DmqRequestMessage
    task: asyncio.Task


class MqServerAdapter:
    """Server Adapter responsible for handling MQ requests"""

    def __init__(
            self,
            adapter_id: str,
            topic: str,
            invoke_handler: Callable[[dict], Any],
            stream_handler: Callable[[dict], AsyncIterator[Any]],
    ):
        self.adapter_id = adapter_id
        self.topic = topic
        self.invoke_handler = invoke_handler
        self.stream_handler = stream_handler
        from openjiuwen.core.runner.runner import Runner
        self.mq: MessageQueueBase = Runner.dist_pubsub
        self.subscription: Optional[SubscriptionBase] = None
        self.active = False
        self._running_tasks: Dict[str, MessageTask] = {}
        self._stream_idle_timers: Dict[str, tuple] = {}
        self._loop = asyncio.get_event_loop()

    def start(self):
        if not self.active:
            self.subscription = self.mq.subscribe(self.topic)
            self.subscription.set_message_handler(self._handle_message)
            self.subscription.activate()
            self.active = True
            logger.info(f"[{self.adapter_id}] Adapter started on {self.topic}")

    async def _handle_message(self, message: DmqRequestMessage) -> None:
        msg_id = message.message_id
        logger.info(f"[{self.adapter_id}] Received message {msg_id}, message_type={message.type}")

        # Discard expired messages directly
        if message.expire_at and message.expire_at <= time.time():
            logger.warning(f"[{self.adapter_id}] Ignoring expired message {msg_id}, "
                           f"expire_at: {message.expire_at}, current_time: {time.time()}")
            return

        # Passive cancellation
        if message.type == DMessageType.STOP:
            await self._cancel_task(msg_id, inner_cancel=False)
            return

        # Duplicate message
        while msg_id in self._running_tasks:
            logger.warning(f"[{self.adapter_id}] Duplicate msg_id {msg_id}, replacing old task")
            await self._cancel_task(msg_id, inner_cancel=True)
            if message.expire_at and message.expire_at <= time.time():
                logger.warning(f"[{self.adapter_id}] Ignoring expired replacement for {msg_id}")
                return

        # Start execution task
        delay = message.expire_at - time.time() if message.expire_at else None
        if delay is not None and delay <= 0:
            return
        task = asyncio.create_task(self._process_message(message))
        self._running_tasks[msg_id] = MessageTask(message, task)
        task.add_done_callback(lambda t: self._cleanup_task(msg_id, t))

        # Scheduled timeout cancellation:
        # - non-stream requests / explicit expire_at: one-shot total deadline
        # - stream requests: resettable idle timer, refreshed on each produced
        #   chunk so active long streams survive while stalled/orphan tasks are
        #   still bounded server-side even if the client cannot send STOP.
        idle_timeout = message.stream_idle_timeout if message.enable_stream else None
        if delay is not None:
            timer = self._loop.call_later(delay, self._timeout_cancel, msg_id, task)
            task.add_done_callback(lambda _: timer.cancel())
        elif idle_timeout is not None and idle_timeout > 0:
            timer = self._loop.call_later(idle_timeout, self._timeout_cancel, msg_id, task)
            task.add_done_callback(lambda _: timer.cancel())
            self._stream_idle_timers[msg_id] = (idle_timeout, timer)
        logger.info(f"[{self.adapter_id}] Submitted task message_id={msg_id}")

    def _refresh_stream_idle_timer(self, msg_id: str) -> None:
        """Restart the idle timer for a stream task after producing a chunk."""
        entry = self._stream_idle_timers.get(msg_id)
        if entry is None:
            return
        idle_timeout, timer = entry
        timer.cancel()
        timer = self._loop.call_later(idle_timeout, self._timeout_cancel, msg_id,
                                      self._running_tasks[msg_id].task)
        self._stream_idle_timers[msg_id] = (idle_timeout, timer)

    def _clear_stream_idle_timer(self, msg_id: str) -> None:
        timers = getattr(self, "_stream_idle_timers", None)
        if timers is None:
            return
        entry = timers.pop(msg_id, None)
        if entry is not None:
            entry[1].cancel()

    async def _process_message(self, message: DmqRequestMessage):
        msg_id = message.message_id
        try:
            if message.enable_stream:
                seq = 0
                async for chunk in self.stream_handler(message.payload):
                    resp = build_stream_response(message, self.adapter_id, chunk, seq, last=False)
                    await self.mq.produce_message(message.reply_topic, resp)
                    seq += 1
                    self._refresh_stream_idle_timer(msg_id)

                final_resp = build_final_response(message, self.adapter_id, seq)
                await self.mq.produce_message(message.reply_topic, final_resp)
            else:
                result = await self.invoke_handler(message.payload)
                resp = build_batch_response(message, self.adapter_id, result)
                await self.mq.produce_message(message.reply_topic, resp)


        except asyncio.CancelledError:
            # Cancellation exception only needs to send error code to client when cancelled internally by adapter stop
            logger.info(f"[{self.adapter_id}] Task {message.message_id} cancelled")
            raise

        except RunnerTermination as e:
            # runner and mq both close before adapter
            logger.info(f"[{self.adapter_id}] Task {message.message_id} cancelled")
            raise e
        except BaseError as e:
            # Runner.run execution exception needs to be returned to client
            logger.warning(f"[{self.adapter_id}] adapter run error msg: {message.message_id}: {e}")
            resp = build_error_response(message, self.adapter_id, e)
            await self.mq.produce_message(message.reply_topic, resp)

        except Exception as e:
            # Runner.run returned unexpected exception, needs to be returned to client
            logger.exception(f"[{self.adapter_id}] Unexpected error: {e}")
            err = build_error(StatusCode.MESSAGE_QUEUE_MESSAGE_PROCESS_EXECUTION_ERROR, reason=str(e))
            resp = build_error_response(message, self.adapter_id, err)
            await self.mq.produce_message(message.reply_topic, resp)

    def _timeout_cancel(self, msg_id: str, task: asyncio.Task) -> None:
        msg_task = self._running_tasks.get(msg_id)
        if msg_task is None or msg_task.task is not task:
            return
        if not task.done():
            logger.warning(f"[{self.adapter_id}] Task {msg_id} expired and will be cancelled")
            task.cancel()

    async def _cancel_task(self, msg_id: str, *, inner_cancel: bool):
        msg_task = self._running_tasks.get(msg_id)
        if not msg_task:
            logger.info(f"[{self.adapter_id}] No task found for msg_id {msg_id} during cancellation")
            return
        message, task = msg_task.message, msg_task.task

        logger.info(f"[{self.adapter_id}] Cancelling task {msg_id}")
        self._clear_stream_idle_timer(msg_id)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            logger.info(f"[{self.adapter_id}] Task {msg_id} successfully cancelled")
            pass
        finally:
            # A duplicate message may have registered a newer task for this
            # msg_id while we were awaiting the old one; only pop the
            # registration when it still refers to the task we cancelled
            # (same race as the _cleanup_task done-callback).
            if self._running_tasks.get(msg_id) is msg_task:
                self._running_tasks.pop(msg_id, None)
                logger.info(f"[{self.adapter_id}] Removed task {msg_id} from running tasks")
            if inner_cancel:
                logger.info(f"[{self.adapter_id}] Sending cancellation error response for task {msg_id}")
                try:
                    err = RunnerTermination(reason=f"Task cancelled by adapter stop ({self.adapter_id})")
                    resp = build_error_response(message, self.adapter_id, err)
                    await self.mq.produce_message(message.reply_topic, resp)
                    logger.info(f"[{self.adapter_id}] Sent cancellation error response for task {msg_id}")
                except Exception as e:
                    logger.warning(f"[{self.adapter_id}] Failed to send cancel error for task {msg_id}: {e}")

    def _cleanup_task(self, msg_id: str, task: asyncio.Task):
        """任务结束清理"""
        # A duplicate message may have replaced this task with a newer one; only
        # pop the registration when it still refers to the finished task itself.
        registered = self._running_tasks.get(msg_id)
        if registered is not None and registered.task is task:
            self._running_tasks.pop(msg_id, None)
            self._clear_stream_idle_timer(msg_id)
        if task.cancelled():
            logger.info(f"[{self.adapter_id}] Task {msg_id} cancelled (cleanup)")
            # Task.exception() raises CancelledError for a cancelled task; the
            # done-callback would otherwise spew an unhandled exception on
            # every timeout/duplicate/stop cancellation.
            return
        exc = task.exception()
        if exc:
            logger.error(f"[{self.adapter_id}] Task {msg_id} failed: {exc}")

    async def stop(self):
        """停止adapter"""
        logger.info(f"[{self.adapter_id}] Stopping adapter...")
        if not self.active:
            return
        self.active = False

        if self.subscription:
            await self.subscription.deactivate()
            self.subscription = None

        logger.info(f"[{self.adapter_id}] Cancelling all running tasks...")
        await asyncio.gather(
            *[self._cancel_task(mid, inner_cancel=True) for mid in list(self._running_tasks.keys())],
            return_exceptions=True,
        )
        logger.info(f"[{self.adapter_id}] Adapter stopped")
