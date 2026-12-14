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

from anyio import fail_after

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
ModelSource = tuple[str, str, str, str | None]
ReportingSources = tuple[str, str, tuple[ModelSource, ...]]
_model_sources: ContextVar[ReportingSources | None] = ContextVar("background_model_sources", default=None)


def current_background_model_sources() -> ReportingSources | None:
    """Trusted source records for the reporting round of the current model call."""
    return _model_sources.get()


@contextmanager
def bind_tool_round(task_id: str):
    """Carry the scheduler task identity into ReAct and its tool-call children."""
    token = _executing_round.set(task_id)
    sources = _model_sources.set(None)
    try:
        yield
    finally:
        _model_sources.reset(sources)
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


class ToolAdmissionFailure(ToolOutput):
    """The managed Shell returned before a process had started."""


class BackgroundReceipt(ToolOutput):
    """Trusted marker produced only after the runtime owns the handle."""


class ToolExecutionHandle(Protocol):
    """A timed foreground wait never cancels the underlying execution."""

    async def wait(self, timeout: float | None = None) -> Any:
        ...

    async def cancel(self) -> None:
        ...

    def is_done(self) -> bool:
        ...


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
    origin_invocation_id: str | None = None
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


class BackgroundNoticeArbiter:
    """Serializes selective claims on the owning event loop. No I/O inside a transition."""

    def __init__(self, runtime, records: dict[str, ToolTaskRecord]):
        self.runtime = runtime
        self._records = records
        self.claims: dict[str, tuple[NoticeQueue, tuple[BackgroundNotice, ...]]] = {}

    def move_to_follow_up(self, limit: int | None = None) -> tuple[BackgroundNotice, ...]:
        items = self.runtime.steering.take_notices(limit=limit)
        for notice in items:
            self.runtime.follow_up.put_nowait(notice)
        return items

    def claim(self, queue: NoticeQueue, limit: int = 8) -> tuple[BackgroundNotice, ...]:
        if self.runtime.closed:
            return ()
        window = self.runtime.notice_window_tokens
        budget = min(32768, window // 4) if window else 32768
        items = queue.take_notices(limit=limit, byte_budget=max(1024, budget))
        if not items:
            return ()
        claim_id = uuid4().hex
        claimed = tuple(replace(item, claim_id=claim_id) for item in items)
        for item in claimed:
            record = self._records[item.task_id]
            record.notice_status = "claimed"
            record.claim_id = claim_id
        self.claims[claim_id] = queue, claimed
        return claimed

    def owns(self, item: BackgroundNotice) -> bool:
        record = self._records.get(item.task_id)
        if self.runtime.closed or record is None:
            return False
        return record.notice_status == "claimed" and record.claim_id == item.claim_id

    def settle(self, items, queue=None) -> tuple[BackgroundNotice, ...]:
        settled = []
        touched = set()
        for item in items:
            if not self.owns(item):
                continue
            record = self._records[item.task_id]
            if queue is not None and record.writing:
                continue
            record.writing = False
            record.claim_id = None
            record.notice_status = "notified" if queue is None else "queued"
            if queue is not None:
                queue.put_nowait(record.notice or item)
            touched.add(item.claim_id)
            settled.append(item)
        for claim_id in touched:
            claim = self.claims.get(claim_id)
            if claim and not any(self.owns(n) for n in claim[1]):
                self.claims.pop(claim_id)
        return tuple(settled)

    def by_id(self, claim_id: str, *, release: bool) -> tuple[BackgroundNotice, ...]:
        claim = self.claims.get(claim_id)
        if claim is None:
            return ()
        queue, items = claim
        # A hook cannot retire a notification while its framework append is in flight.
        idle = (n for n in items if self.owns(n) and not self._records[n.task_id].writing)
        return self.settle(idle, queue if release else None)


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
        # Consecutive autonomous turns since genuine input; a turn boundary alone does not reset the cap.
        self.system_depth = 0
        self.turn_admitted = True
        self.origin_invocation_id: str | None = None
        self.reporting_sources: ReportingSources | None = None
        self.turn_id: str | None = None
        self.execution_id: str | None = None
        self._aborting_turn: str | None = None
        self.system_claim: tuple[BackgroundNotice, ...] = ()
        self._records: dict[str, ToolTaskRecord] = {}
        self.arbiter = BackgroundNoticeArbiter(self, self._records)
        self._executions: set[asyncio.Task] = set()
        self._foreground: dict[asyncio.Task, str] = {}
        self._callbacks: set[asyncio.Task] = set()
        self._sequence = count(1)
        self._receipt_retry: asyncio.Task | None = None
        self.notice_window_tokens: int | None = None
        self._closed = False
        self.accepting = True

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def accepting_handoffs(self) -> bool:
        return self.accepting and not self._closed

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

    def begin_turn(self, turn_id: str, execution_id: str, notices: tuple[BackgroundNotice, ...],
                   *, admitted: bool = True, origin_invocation_id: str | None = None, resume_sources=None) -> None:
        self.turn_admitted = admitted
        self.origin_invocation_id = origin_invocation_id
        self.reporting_sources = resume_sources
        if notices:
            self.reporting_sources = (self.session_id, turn_id, tuple(
                (n.task_id, n.origin_request_id, n.tool_call_id, n.origin_invocation_id) for n in notices
            ))
        self.turn_id = turn_id
        self._aborting_turn = None
        self.execution_id = execution_id
        self.system_claim = notices
        if notices:
            self.system_depth += 1

    def defer_system_turn(self) -> None:
        """Return an unstarted report to its queue without consuming a system-round allowance."""
        if self.system_claim:
            self.release(self.system_claim, self.follow_up)
            self.system_claim = ()
            self.system_depth = max(0, self.system_depth - 1)
            self.reporting_sources = None

    def bind_model_sources(self, notifications=()) -> None:
        if self.reporting_sources is None:
            return
        if notifications:
            sid, turn, existing = self.reporting_sources
            items = {item[0]: item for item in existing}
            for n in notifications:
                items[n["task_id"]] = (
                    n["task_id"], n["origin_request_id"], n["tool_call_id"], n.get("origin_invocation_id")
                )
            self.reporting_sources = sid, turn, tuple(items.values())
        _model_sources.set(self.reporting_sources)

    async def dispatch(
        self,
        tool: Tool,
        inputs: Any,
        *,
        tool_name: str,
        tool_call_id: str,
        invoke: Callable[[Any], Awaitable],
        inline_timeout: float,
        hard_timeout: float,
        explicit_timeout: Callable[[], float | None],
    ):
        """Route calls on an attached runtime while preserving ordinary tool deadlines."""
        policy = self.registry.get_policy(tool_name)
        requested = isinstance(inputs, dict) and (inputs.get("run_in_background") or inputs.get("background"))
        if not isinstance(inputs, dict) or policy is None or (policy.auto_background_after_ms is None and not requested):
            with fail_after(inline_timeout):
                return await invoke(inputs)

        declared_timeout = explicit_timeout()
        resolve_timeout = getattr(tool, "get_call_timeout", None)
        tool_timeout = resolve_timeout(inputs) if callable(resolve_timeout) else declared_timeout
        if tool_timeout is not None and tool_timeout > 0:
            hard_timeout = min(hard_timeout, tool_timeout)
        return await self.execute(
            tool, inputs, tool_call_id=tool_call_id, invoke=invoke,
            hard_timeout=hard_timeout, explicit_timeout=declared_timeout,
        )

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
        active_turn = self.accepting_handoffs and bool(self.turn_id)
        if not active_turn or policy is None or not tool.supports_background_execution():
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
            return ToolAdmissionFailure(success=False, error="Hard timeout does not exceed the foreground wait window.")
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
            origin_invocation_id=self.origin_invocation_id,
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
            if capture.started is not None:
                # Keep launch covered by the hard deadline. Only the foreground
                # handoff window starts when the Shell confirms its process.
                if immediate:
                    capture.ownership_decided = asyncio.Event()
                started = asyncio.create_task(capture.started.wait())
                try:
                    await asyncio.wait({started, task}, return_when=asyncio.FIRST_COMPLETED)
                    if task.done():
                        return task.result()
                finally:
                    started.cancel()
            if not immediate:
                if capture.started_at is not None:
                    window = max(0.0, capture.started_at + window - asyncio.get_running_loop().time())
                try:
                    return await handle.wait(window)
                except TimeoutError:
                    if handle.is_done():
                        return task.result()
            error = self._capacity_error(owns_reservation=immediate)
            origin_active = self.turn_id == record.origin_request_id and self._aborting_turn != record.origin_request_id
            if error or not self.accepting_handoffs or not origin_active:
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
                if capture.started is not None and not capture.started.is_set() and isinstance(result, ToolOutput):
                    return ToolAdmissionFailure(**result.model_dump())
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
                        head = limit // 2
                        tail = limit - head
                        excerpt = excerpt[:head] + excerpt[-tail:]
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
                    origin_invocation_id=record.origin_invocation_id,
                )
                self._finish(record, status)
                self._queue_if_ready(record)
        finally:
            capture.close_spools()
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
        except Exception:  # The write may already have committed. Keep the original context.
            if not self._closed and (self._receipt_retry is None or self._receipt_retry.done()):
                self._receipt_retry = asyncio.create_task(self._retry_receipts())
                self._callbacks.add(self._receipt_retry)
                self._receipt_retry.add_done_callback(self._callbacks.discard)
                logger.warning("Deferring confirmation of background receipt %s", task_id)
            return
        if present:
            self.mark_receipt_written(task_id)
        else:
            record.receipt_context = None
            record.notice_status = "discarded"
            await self.cancel_task(task_id)

    async def _retry_receipts(self) -> None:
        delay = 0.1
        while not self._closed:
            await asyncio.sleep(delay)
            for record in tuple(self._records.values()):
                if record.receipt_context is not None and not record.receipt_writing:
                    await self.reconcile_receipt(record.task_id)
            if not any(r.receipt_context is not None and not r.receipt_writing for r in self._records.values()):
                return
            delay = min(5.0, delay * 2)

    def _queue_if_ready(self, record: ToolTaskRecord) -> None:
        if self.closed or record.notice_status != "waiting":
            return
        if record.receipt_written and record.notice:
            record.notice_status = "queued"
            self.steering.put_nowait(record.notice)
            self._on_ready()

    def move_to_follow_up(self) -> None:
        self.arbiter.move_to_follow_up()

    def claim(self, queue: NoticeQueue, limit: int = 8) -> tuple[BackgroundNotice, ...]:
        return self.arbiter.claim(queue, limit)

    def release(self, notices: tuple[BackgroundNotice, ...], queue: NoticeQueue) -> None:
        self.arbiter.settle(notices, queue)

    @staticmethod
    def _written_ids(context) -> set[str]:
        written = set()
        for message in context.get_messages():
            if message.metadata.get("message_origin") == BACKGROUND_ORIGIN:
                written.update(message.metadata.get("background_task_ids", ()))
        return written

    async def _confirm_system_write(self, notices, message, context, kwargs):
        """Retain the accepted turn and its reader while the outcome of its append is unknown."""
        delay = 0.1
        inspect_first = any(self._records[n.task_id].uncertain_write for n in notices)
        while not self._closed and all(self.arbiter.owns(n) for n in notices):
            if inspect_first:
                try:
                    written = self._written_ids(context)
                except OSError:
                    await asyncio.sleep(delay)
                    delay = min(5.0, delay * 2)
                    continue
                missing = tuple(n for n in notices if n.task_id not in written)
                if not missing:
                    return
                message = notification_message(missing)
            try:
                await context.add_messages(message, **kwargs)
                return
            except OSError:
                # Never repeat an ambiguous append until a successful read proved absence.
                for n in notices:
                    record = self._records.get(n.task_id)
                    if record:
                        record.uncertain_write = True
                if inspect_first:
                    await asyncio.sleep(delay)
                    delay = min(5.0, delay * 2)
                inspect_first = True
        raise asyncio.CancelledError

    async def deliver(self, notices, queue, context, **kwargs):
        """Confirm only after a context write, including write-then-raise outcomes."""
        notices = tuple(n for n in notices if self.arbiter.owns(n) and not self._records[n.task_id].writing)
        if not notices:
            return None
        recovered = ()
        accepted_system_turn = queue is self.follow_up and bool(self.system_claim)
        if not accepted_system_turn and any(self._records[n.task_id].uncertain_write for n in notices):
            try:
                written = self._written_ids(context)
            except Exception:
                self.release(notices, queue)
                raise
            recovered = tuple(n for n in notices if n.task_id in written)
            self._commit(recovered)
            notices = tuple(n for n in notices if n.task_id not in written)
            if not notices:
                return notification_message(recovered)
        message = notification_message(notices)
        for n in notices:
            self._records[n.task_id].writing = True
        try:
            if accepted_system_turn:
                await self._confirm_system_write(notices, message, context, kwargs)
            else:
                await context.add_messages(message, **kwargs)
        except BaseException as exc:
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
            from openjiuwen.core.runner.callback.errors import AbortError
            append_error = isinstance(exc, Exception) and not isinstance(exc, AbortError)
            if append_error and all(n.task_id in written for n in notices):
                return notification_message(recovered + notices) if recovered else message
            raise
        self._commit(notices)
        return notification_message(recovered + notices) if recovered else message

    def _commit(self, notices) -> None:
        self.arbiter.settle(notices)
        self._prune()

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
        jobs = []
        for record in self._records.values():
            if record.origin_request_id != turn_id:
                continue
            unconfirmed = not record.receipt_written and record.receipt_context is None
            if cancel_background_tasks or unconfirmed:
                jobs.append(record.task_id)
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
        for queue, items in tuple(self.arbiter.claims.values()):
            self.release(items, queue)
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
        self.arbiter.claims.clear()
        self._records.clear()
