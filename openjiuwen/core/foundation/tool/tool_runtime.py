# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Session-owned execution and two-phase admission of background tool results."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, field, replace
from itertools import count
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.tool.background_notice import (
    BACKGROUND_ORIGIN,
    BackgroundNotice,
    NoticeQueue,
    notification_message,
)
from openjiuwen.core.foundation.tool.background_output import ToolExecutionContext, current_execution, write_output
from openjiuwen.core.foundation.tool.base import Tool, ToolBackgroundConfig, ToolCard
from openjiuwen.core.foundation.tool.schema import ToolOutput

_executing_round: ContextVar[str | None] = ContextVar("background_execution_round", default=None)
_generations = count(1)


@contextmanager
def bind_tool_round(task_id: str):
    """Carry the scheduler task identity into ReAct and its tool-call children."""
    token = _executing_round.set(task_id)
    try:
        yield
    finally:
        _executing_round.reset(token)


class ToolRegistry:
    """A live view of the manager's registered cards, including removals and reloads."""

    def __init__(self, lookup: Callable[[str], ToolCard | None]):
        self._lookup = lookup

    def get_policy(self, name: str) -> ToolBackgroundConfig | None:
        card = self._lookup(name)
        if isinstance(card, ToolCard) and card.background.allow_background:
            return card.background
        return None


class BackgroundReceipt(ToolOutput):
    """Trusted marker produced only after the runtime owns the handle."""


class ToolExecutionHandle(Protocol):
    """A timed foreground wait never cancels the underlying execution."""

    async def wait(self, timeout: float | None = None) -> Any: ...

    async def cancel(self) -> None: ...

    def is_done(self) -> bool: ...


@dataclass
class CoroutineExecutionHandle:
    task: asyncio.Task

    async def wait(self, timeout: float | None = None):
        done, _ = await asyncio.wait({self.task}, timeout=timeout)
        if not done:
            raise TimeoutError
        return self.task.result()

    async def cancel(self) -> None:
        if not self.task.done() and not self.task.cancelling():
            self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)

    def is_done(self) -> bool:
        return self.task.done()


@dataclass
class ToolTaskRecord:
    task_id: str
    tool_call_id: str
    origin_request_id: str
    tool_name: str
    label: str
    output_file: str | None = None
    workspace: Path | None = None
    output_written: bool = False
    status: str = "running"
    notice_status: str = "waiting"
    receipt_written: bool = False
    receipt_writing: bool = False
    receipt_context: Any = None
    uncertain_write: bool = False
    claim_id: str | None = None
    writing: bool = False
    handle: ToolExecutionHandle | None = None
    notice: BackgroundNotice | None = None
    finished: asyncio.Event = field(default_factory=asyncio.Event)

    def snapshot(self, session_id: str, generation: int) -> dict:
        return {
            "session_id": session_id,
            "run_generation": generation,
            "task_id": self.task_id,
            "tool_call_id": self.tool_call_id,
            "origin_request_id": self.origin_request_id,
            "tool_name": self.tool_name,
            "label": self.label,
            "status": self.status,
            "output_file": self.output_file,
        }


class ToolRuntime:
    """All state transitions are synchronous on one session event loop.

    Awaitable tool execution, output I/O, context writes and host callbacks
    run outside those transitions. An execution task is never launched twice.
    """

    def __init__(
        self,
        session_id: str,
        *,
        registry: ToolRegistry,
        steering: NoticeQueue,
        follow_up: NoticeQueue,
        on_ready: Callable[[], None],
        on_state: Callable[[dict], Any] | None = None,
        workspace: Path | Callable[[str], Path | None] | None = None,
        max_running: int = 8,
        max_system_turns: int = 8,
    ):
        self.session_id = session_id
        self.generation = next(_generations)
        self.registry = registry
        self.steering = steering
        self.follow_up = follow_up
        self.workspace = workspace
        self._on_ready = on_ready
        self._on_state = on_state
        self._max_running = max_running
        self._reserved_slots = 0
        self._max_system_turns = max_system_turns
        self.system_depth = 0
        self.turn_id: str | None = None
        self.execution_id: str | None = None
        self._aborting_turn: str | None = None
        self.system_claim: tuple[BackgroundNotice, ...] = ()
        self._records: dict[str, ToolTaskRecord] = {}
        self._executions: set[asyncio.Task] = set()
        self._foreground: dict[asyncio.Task, str] = {}
        self._callbacks: set[asyncio.Task] = set()
        self._sequence = count(1)
        self._closed = False
        self.accepting = True

    def _broadcast(self, record: ToolTaskRecord) -> None:
        if self._on_state is None or self._closed:
            return
        event = record.snapshot(self.session_id, self.generation)

        async def publish():
            try:
                result = self._on_state(event)
                if inspect.isawaitable(result):
                    await result
            except Exception:  # noqa: BLE001 - a host observer cannot change the task outcome
                logger.exception("Background task state callback failed")

        task = asyncio.create_task(publish())
        self._callbacks.add(task)
        task.add_done_callback(self._callbacks.discard)

    def get_task(self, task_id: str) -> dict | None:
        record = self._records.get(task_id)
        if record is None:
            return None
        snapshot = record.snapshot(self.session_id, self.generation)
        snapshot["notice_status"] = record.notice_status
        if record.notice:
            snapshot.update(excerpt=record.notice.excerpt, exit_code=record.notice.exit_code)
        return snapshot

    def list_running_tasks(self) -> list[dict]:
        return [r.snapshot(self.session_id, self.generation) for r in self._records.values() if r.status == "running"]

    def has_unfinished_work(self) -> bool:
        return any(
            r.status == "running" or r.notice_status not in ("notified", "discarded")
            for r in self._records.values()
        )

    async def wait(self, task_id: str, timeout: float | None = None) -> dict | None:
        record = self._records.get(task_id)
        if record is None:
            return None
        try:
            await asyncio.wait_for(record.finished.wait(), timeout)
        except TimeoutError:
            pass
        return self.get_task(task_id)

    def _capacity_error(self, *, owns_reservation: bool = False) -> str | None:
        if self.system_depth >= self._max_system_turns:
            return "Background system turn limit reached; report the available results."
        occupied = self._reserved_slots + sum(r.status == "running" for r in self._records.values())
        if occupied - int(owns_reservation) >= self._max_running:
            return "Background task limit reached; wait for a running task to finish."
        return None

    def owns_current_execution(self) -> bool:
        return not self._closed and (self.execution_id is None or _executing_round.get() == self.execution_id)

    def begin_turn(self, turn_id: str, execution_id: str, notices: tuple[BackgroundNotice, ...]) -> None:
        self.turn_id = turn_id
        self._aborting_turn = None
        self.execution_id = execution_id
        self.system_claim = notices
        if notices:
            self.system_depth += 1

    async def execute(
        self,
        tool: Tool,
        inputs: dict,
        *,
        tool_call_id: str,
        invoke: Callable[[dict], Awaitable],
        hard_timeout: float,
        explicit_timeout: float | None,
    ):
        policy = self.registry.get_policy(tool.card.name)
        if self.turn_id is not None and self.turn_id == self._aborting_turn:
            return ToolOutput(success=False, error="Origin turn was interrupted.")
        flags = (inputs.get("run_in_background"), inputs.get("background"))
        if any(value is not None and not isinstance(value, bool) for value in flags):
            return ToolOutput(success=False, error="Background execution flags must be boolean.")
        immediate = True in flags
        if (
            self._closed
            or not self.accepting
            or not self.turn_id
            or policy is None
            or not tool.supports_background_execution()
        ):
            if immediate:
                return ToolOutput(success=False, error="Background execution is unavailable.")
            async with asyncio.timeout(hard_timeout):
                return await invoke(inputs)
        # A card may be reconfigured while this execution is still in flight.
        policy = policy.model_copy()
        arguments = dict(inputs)
        arguments.pop("run_in_background", None)
        arguments.pop("background", None)
        window = None if policy.auto_background_after_ms is None else policy.auto_background_after_ms / 1000
        if immediate:
            window = 0.0
        if window is None:
            async with asyncio.timeout(hard_timeout):
                return await invoke(arguments)
        if explicit_timeout is not None and explicit_timeout <= window:
            return ToolOutput(success=False, error="Hard timeout does not exceed the foreground wait window.")
        error = self._capacity_error() if immediate else None
        if error:
            return ToolOutput(success=False, error=error)
        task_id = "bg_" + uuid4().hex
        label = str(inputs.get("description") or inputs.get("command") or tool.card.name).partition("\n")[0][:60]
        record = ToolTaskRecord(
            task_id,
            tool_call_id,
            self.turn_id,
            tool.card.name,
            label,
        )
        capture = ToolExecutionContext(policy.max_output_bytes, policy.excerpt_max_chars)
        if getattr(tool, "requires_shell_start", False) is True:
            capture.started = asyncio.Event()
        invocation_context = copy_context()
        start = asyncio.Event()
        task = asyncio.create_task(
            self._run(record, capture, policy, tool, arguments, invoke, hard_timeout, start), context=invocation_context
        )
        handle = CoroutineExecutionHandle(task)
        self._executions.add(task)
        self._foreground[task] = record.origin_request_id
        task.add_done_callback(self._execution_done)
        if immediate:
            self._reserved_slots += 1
        try:
            start.set()
            if not immediate:
                try:
                    return await handle.wait(window)
                except TimeoutError:
                    if handle.is_done():
                        return task.result()
            if capture.started is not None and not capture.started.is_set():
                # A denied/invalid shell call or a launch failure must return
                # its ordinary error, not a receipt promising a running job.
                capture.ownership_decided = asyncio.Event()
                started = asyncio.create_task(capture.started.wait())
                try:
                    await asyncio.wait({started, task}, return_when=asyncio.FIRST_COMPLETED)
                    if task.done():
                        return task.result()
                finally:
                    started.cancel()
            error = self._capacity_error(owns_reservation=immediate)
            if (
                error
                or self._closed
                or not self.accepting
                or self.turn_id != record.origin_request_id
                or self._aborting_turn == record.origin_request_id
            ):
                await handle.cancel()
                if error and not immediate:
                    error += " The foreground call had started; check for partial side effects before retrying."
                return ToolOutput(success=False, error=error or "Origin turn ended before background handoff.")
            # Ownership transfer: no await between detaching, registering and returning the receipt.
            from openjiuwen.core.sys_operation.cwd import snapshot_execution_cwd

            try:
                root = self.workspace(self.session_id) if callable(self.workspace) else self.workspace
                if root is not None:
                    record.workspace = Path(root).absolute()
                    record.output_file = f".outputs/bg_tasks/{task_id}.output"
            except Exception:  # noqa: BLE001 - use the inline excerpt when a host resolver fails
                logger.exception("Background workspace resolution failed for %s", task_id)
            invocation_context.run(snapshot_execution_cwd)
            capture.detach()
            self._foreground.pop(task, None)
            record.handle = handle
            self._records[task_id] = record
            self._broadcast(record)
            return BackgroundReceipt(
                success=True,
                data={
                    "status": "running",
                    "pending": True,
                    "background_task_id": task_id,
                    "output_file": record.output_file,
                    "content": f"started background job {task_id}",
                },
            )
        except BaseException:
            if not capture.detached:
                await handle.cancel()
            raise
        finally:
            if immediate:
                self._reserved_slots -= 1

    def _execution_done(self, task: asyncio.Task) -> None:
        self._executions.discard(task)
        self._foreground.pop(task, None)
        if not task.cancelled():
            task.exception()

    async def _run(self, record, capture, policy, tool, arguments, invoke, hard_timeout, start):
        await start.wait()
        token = current_execution.set(capture)
        try:
            try:
                async with asyncio.timeout(hard_timeout):
                    result = await invoke(arguments)
                status = "failed" if getattr(result, "success", True) is False else "completed"
                if capture.timed_out:
                    status = "timed_out"
            except TimeoutError:
                status = "timed_out"
                result = ToolOutput(success=False, error=f"Tool exceeded its hard timeout ({hard_timeout:g}s).")
            except Exception as exc:  # a detached tool reports failures through its completion notification
                if not capture.detached:
                    raise
                status = "failed"
                result = ToolOutput(success=False, error=str(exc))
            if not capture.detached:
                return result
            try:
                rendered = tool.render_for_llm(result)
                text = capture.shell_text() if capture.has_shell_output else rendered
                if not text:
                    text = rendered
                excerpt = (capture.shell_text(tail=True) or rendered) if capture.has_shell_output else rendered
                if len(excerpt) > policy.excerpt_max_chars:
                    limit = policy.excerpt_max_chars
                    if policy.excerpt_mode == "tail":
                        excerpt = excerpt[-limit:]
                    else:
                        excerpt = excerpt[: limit // 2] + excerpt[-(limit - limit // 2) :]
                await self._store_output(record, text, policy.max_output_bytes, capture.truncated)
            except Exception as exc:  # noqa: BLE001 - rendering is a tool-provided extension point
                record.output_file = None
                status = "failed"
                excerpt = str(exc)[: policy.excerpt_max_chars]
            if record.notice_status != "discarded" and not self._closed:
                record.notice = BackgroundNotice(
                    next(self._sequence),
                    record.task_id,
                    record.origin_request_id,
                    record.tool_call_id,
                    record.tool_name,
                    record.label,
                    status,
                    excerpt,
                    capture.exit_code,
                    record.output_file,
                )
                self._finish(record, status)
                self._queue_if_ready(record)
        finally:
            current_execution.reset(token)

    async def _store_output(self, record: ToolTaskRecord, text: str, limit: int, truncated: bool) -> None:
        if record.workspace is None:
            return
        writer = asyncio.create_task(
            asyncio.to_thread(write_output, record.workspace, record.task_id, text, limit, truncated)
        )
        try:
            await asyncio.shield(writer)
            record.output_written = True
        except OSError:
            record.output_file = None
            logger.warning("Background output unavailable for %s", record.task_id)
        except asyncio.CancelledError:
            # Session teardown must outlive the physical writer, even on cancellation.
            await asyncio.gather(writer, return_exceptions=True)
            record.output_written = not writer.cancelled() and writer.exception() is None
            raise

    def _finish(self, record: ToolTaskRecord, status: str) -> None:
        if record.status == "running":
            record.status = status
            if status == "cancelled" and not record.output_written:
                record.output_file = None
            record.handle = None
            record.finished.set()
            self._broadcast(record)

    def mark_receipt_written(self, task_id: str) -> None:
        record = self._records.get(task_id)
        if record:
            record.receipt_writing = False
            record.receipt_context = None
            record.receipt_written = True
            self._queue_if_ready(record)

    def begin_receipt_write(self, task_id: str, context) -> None:
        record = self._records.get(task_id)
        if record is not None:
            record.receipt_context = context
            record.receipt_writing = True

    async def reconcile_receipt(self, task_id: str) -> None:
        """Distinguish a failed write from an exception raised after the append."""
        record = self._records.get(task_id)
        if record is None or record.receipt_context is None:
            return
        record.receipt_writing = False
        try:
            present = any(
                msg.metadata.get("background_task_id") == task_id and msg.metadata.get("background_pending")
                for msg in record.receipt_context.get_messages()
            )
        except Exception:  # noqa: BLE001 - retain evidence until the next boundary or teardown
            logger.warning("Unable to confirm background receipt for %s", task_id)
            return
        if present:
            self.mark_receipt_written(task_id)
        else:
            record.receipt_context = None
            record.notice_status = "discarded"
            await self.cancel_task(task_id)

    def _queue_if_ready(self, record: ToolTaskRecord) -> None:
        if record.receipt_written and record.notice and record.notice_status == "waiting" and not self._closed:
            record.notice_status = "queued"
            self.steering.put_nowait(record.notice)
            self._on_ready()

    def move_to_follow_up(self) -> None:
        for notice in self.steering.take_notices():
            self.follow_up.put_nowait(notice)

    def claim(self, queue: NoticeQueue) -> tuple[BackgroundNotice, ...]:
        notices = queue.take_notices()
        if not notices:
            return ()
        claim_id = uuid4().hex
        for n in notices:
            self._records[n.task_id].notice_status = "claimed"
            self._records[n.task_id].claim_id = claim_id
        return tuple(replace(n, claim_id=claim_id) for n in notices)

    def release(self, notices: tuple[BackgroundNotice, ...], queue: NoticeQueue) -> None:
        for n in notices:
            record = self._records.get(n.task_id)
            if (
                record
                and record.notice_status == "claimed"
                and record.claim_id == n.claim_id
                and not record.writing
                and not self._closed
            ):
                record.notice_status = "queued"
                record.claim_id = None
                queue.put_nowait(n)

    @staticmethod
    def _written_ids(context) -> set[str]:
        return {
            task_id
            for message in context.get_messages()
            if message.metadata.get("message_origin") == BACKGROUND_ORIGIN
            for task_id in message.metadata.get("background_task_ids", [])
        }

    async def deliver(self, notices, queue, context, **kwargs):
        """Confirm only after a context write, including write-then-raise outcomes."""
        notices = tuple(n for n in notices if self._owns_claim(n) and not self._records[n.task_id].writing)
        if not notices:
            return None
        if any(self._records[n.task_id].uncertain_write for n in notices):
            try:
                written = self._written_ids(context)
            except Exception:
                self.release(notices, queue)
                raise
            self._commit(n for n in notices if n.task_id in written)
            notices = tuple(n for n in notices if n.task_id not in written)
            if not notices:
                return None
        message = notification_message(notices)
        for n in notices:
            self._records[n.task_id].writing = True
        try:
            await context.add_messages(message, **kwargs)
        except BaseException:
            # The writer may have appended before raising. If inspection is also
            # unavailable, retain this uncertainty across batch merges and retries.
            for n in notices:
                record = self._records.get(n.task_id)
                if record:
                    record.writing = False
                    record.uncertain_write = True
            try:
                written = self._written_ids(context)
            except Exception:  # noqa: BLE001 - preserve write uncertainty if the context backend also fails
                written = set()
            self._commit(n for n in notices if n.task_id in written)
            self.release(notices, queue)
            raise
        self._commit(notices)
        return message

    def _commit(self, notices) -> None:
        for n in notices:
            if self._owns_claim(n):
                record = self._records[n.task_id]
                record.writing = False
                record.claim_id = None
                record.notice_status = "notified"
        self._prune()

    def _owns_claim(self, notice: BackgroundNotice) -> bool:
        record = self._records.get(notice.task_id)
        return bool(
            not self._closed and record and record.notice_status == "claimed" and record.claim_id == notice.claim_id
        )

    def _prune(self) -> None:
        retired = [
            r.task_id
            for r in self._records.values()
            if r.finished.is_set() and r.notice_status in ("notified", "discarded")
        ]
        for task_id in retired[:-128]:
            del self._records[task_id]

    async def cancel_task(self, task_id: str) -> str:
        record = self._records.get(task_id)
        if record is None:
            return "not_found"
        if record.status != "running":
            return "already_terminal"
        record.notice_status = "discarded"
        if record.handle:
            await record.handle.cancel()
        self._finish(record, "cancelled")
        self._prune()
        return "cancelled"

    def close_handoff(self, turn_id: str) -> None:
        if self.turn_id == turn_id:
            self._aborting_turn = turn_id

    async def abort_turn(self, turn_id: str, *, cancel_background_tasks: bool = False) -> None:
        """Interrupt this turn's foreground handles; receipt-confirmed jobs survive by default."""
        self.close_handoff(turn_id)
        handles = [CoroutineExecutionHandle(task) for task, owner in self._foreground.items() if owner == turn_id]
        jobs = [
            r.task_id
            for r in self._records.values()
            if r.origin_request_id == turn_id
            and (cancel_background_tasks or (not r.receipt_written and r.receipt_context is None))
        ]
        await asyncio.gather(*(handle.cancel() for handle in handles), *(self.cancel_task(job) for job in jobs))

    async def end_turn(self, turn_id: str) -> None:
        if self.turn_id != turn_id:
            return
        self.turn_id = None
        self.execution_id = None
        for r in tuple(self._records.values()):
            if r.receipt_context is not None and not r.receipt_writing:
                await self.reconcile_receipt(r.task_id)
            if r.origin_request_id == turn_id and not r.receipt_written and r.receipt_context is None:
                r.notice_status = "discarded"
        await self.abort_turn(turn_id)
        self.release(self.system_claim, self.follow_up)
        self.system_claim = ()
        self.move_to_follow_up()
        self._prune()

    async def terminate_session(self) -> None:
        if not self._closed:
            self.generation = next(_generations)
        self._closed = True
        self.turn_id = None
        self.system_claim = ()
        self.steering.take_notices()
        self.follow_up.take_notices()
        tasks = tuple((self._executions | self._callbacks) - {asyncio.current_task()})
        for task in tasks:
            if not task.done() and not task.cancelling():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for r in self._records.values():
            r.notice_status = "discarded"
            self._finish(r, "cancelled")
        self._records.clear()
