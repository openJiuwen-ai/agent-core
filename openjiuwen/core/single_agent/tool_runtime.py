# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Single-loop runtime for opt-in, session-owned tool executions."""

from __future__ import annotations

import asyncio
import inspect
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

import anyio

from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.tool.base import Tool, ToolBackgroundConfig, ToolCard
from openjiuwen.core.foundation.tool.execution_context import tool_execution_context
from openjiuwen.core.single_agent.tool_registry import ToolRegistry
from openjiuwen.core.foundation.tool.schema import ToolOutput
from openjiuwen.core.sys_operation._process_owner import process_tree_ownership_enabled
from openjiuwen.core.sys_operation.execution_environment import ExecutionEnvironment, execution_environment_scope
from openjiuwen.core.sys_operation.managed_shell import ManagedShellRun, wait_for_cleanup

if TYPE_CHECKING:
    from openjiuwen.core.session.agent import Session
    from openjiuwen.core.single_agent.rail.base import AgentCallbackContext

TaskStatus = Literal["completed", "failed", "timed_out", "cancelled"]
CancelResult = Literal["cancelled", "already_terminal", "not_found"]
_TERMINAL_CACHE_SIZE = 128
_CAPACITY_ERROR = "Too many background tasks; wait for an existing task to finish."


@dataclass(frozen=True)
class ToolExecutionContext:
    """Framework context captured after the permission rails allow a call."""

    session: Session
    cwd: str
    hard_timeout: float
    execution_env: ExecutionEnvironment
    callback_context: AgentCallbackContext | None = None
    invoke_kwargs: dict[str, Any] | None = field(default=None, kw_only=True, repr=False)


@dataclass(frozen=True)
class ToolTask:
    """Public identity of a detached task, without its handle or output path."""

    task_id: str
    session_id: str
    run_generation: int
    tool_name: str
    tool_call_id: str
    origin_turn_id: str
    label: str
    command: str = field(default="", kw_only=True, repr=False)
    started_at: int | None = field(default=None, kw_only=True)
    elapsed_ms: int = field(default=0, kw_only=True)
    background_hint_after_ms: int | None = field(default=None, kw_only=True)


@dataclass(frozen=True)
class ToolTaskCompleted(ToolTask):
    """Completion payload sent only after the corresponding receipt is written."""

    status: TaskStatus
    exit_code: int | None
    error: str | None
    output_excerpt: str
    truncated: bool


ToolTaskCompletedCallback = Callable[[ToolTaskCompleted], Awaitable[None] | None]


@dataclass(frozen=True)
class TaskSnapshot:
    """One session's visible jobs and separately addressable foreground calls."""

    tasks: tuple[ToolTask, ...]
    candidates: tuple[ToolTask, ...]


@dataclass(frozen=True)
class TaskUpdate:
    """Host observation only. Model delivery still requires a written receipt."""

    kind: Literal["candidate", "withdrawn", "task", "removed"]


TaskStateCallback = Callable[[TaskUpdate], None]


class BackgroundLaunch(ToolOutput):
    """Trusted runtime receipt; ordinary tools' output data cannot forge it."""

    task_id: str


@dataclass(frozen=True)
class _Invocation:
    cwd: str
    shell: ManagedShellRun


_current: ContextVar[tuple[ToolCard, asyncio.Task | None, _Invocation] | None] = ContextVar(
    "runtime_tool_execution", default=None,
)


def background_request_value(tool: Tool, inputs: dict[str, Any]) -> object:
    """Read the explicit flag, preferring the public name even when it is false."""
    for attr in ("background_request_parameter", "background_request_alias"):
        name = getattr(tool, attr, None)
        if isinstance(name, str) and name in inputs:
            return inputs[name]
    return False


def current_tool_execution(card: ToolCard) -> _Invocation | None:
    """Return the managed invocation only to its tool in its own task."""
    active = _current.get()
    if active is not None and active[0] is card and active[1] is asyncio.current_task():
        return active[2]
    return None


@dataclass
class ToolExecutionHandle:
    """The same invoke task and shell ownership before and after handoff."""

    task: asyncio.Task[tuple[ToolOutput, TaskStatus]]
    shell: ManagedShellRun
    stopping: bool = False

    def cancel(self) -> None:
        """Request cancellation exactly once; the task completes after cleanup."""
        if not self.stopping and not self.task.done():
            self.stopping = True
            self.task.cancel()


@dataclass
class _Run:
    task: ToolTask
    handle: ToolExecutionHandle
    callback: ToolTaskCompletedCallback
    explicit: bool
    detached: bool = False
    receipt_written: bool = False
    discarded: bool = False
    completion: ToolTaskCompleted | None = None
    delivery: asyncio.Task[None] | None = None
    detach_signal: asyncio.Future[None] | None = None
    handoff: asyncio.Future[str] | None = None

    def elapsed_ms(self) -> int:
        started = self.handle.shell.started
        if not started.done() or started.cancelled():
            return 0
        return max(0, int((asyncio.get_running_loop().time() - started.result()) * 1000))


class ToolRuntime:
    """Manage opt-in local shell jobs with an independent execution deadline.

    A runtime belongs to one event loop. All admission, ownership and notification
    transitions are synchronous within that loop; no transition awaits a callback.
    """

    def __init__(self, registry: ToolRegistry, *, max_background_tasks: int = 8) -> None:
        if max_background_tasks < 1:
            raise ValueError("max_background_tasks must be positive")
        self.registry = registry
        self._limit = max_background_tasks
        self._callback: ToolTaskCompletedCallback | None = None
        self._runs: dict[str, _Run] = {}
        self._terminal: OrderedDict[str, ToolTaskCompleted] = OrderedDict()
        self._generations: dict[str, int] = {}
        self._state_callback: TaskStateCallback | None = None
        self._manual = False

    def set_task_state_callback(
        self, callback: TaskStateCallback | None, *, allow_manual: bool = False,
    ) -> None:
        """Bind a nonblocking event sink. Only opted-in hosts can detach foreground calls."""
        self._state_callback = callback
        self._manual = callback is not None and allow_manual

    def _emit(self, update: TaskUpdate) -> None:
        if self._state_callback is not None:
            try:
                self._state_callback(update)
            except Exception:
                logger.exception("Background task state callback failed")

    def list_tasks(self, session_id: str) -> TaskSnapshot:
        """Capture state in the owning loop, including results awaiting model delivery."""
        tasks, candidates = [], []
        for run in self._runs.values():
            if run.task.session_id != session_id:
                continue
            if run.detached and run.completion is None:
                tasks.append(replace(run.task, elapsed_ms=run.elapsed_ms()))
            elif run.detach_signal is not None and not run.discarded:
                candidates.append(run.task)
        tasks.extend(task for task in self._terminal.values() if task.session_id == session_id)
        return TaskSnapshot(tuple(tasks), tuple(candidates))

    def remove_finished_task(self, session_id: str, task_id: str) -> bool:
        """Forget one terminal row without touching live jobs, receipts or notices."""
        record = self._terminal.get(task_id)
        if record is None or record.session_id != session_id:
            return False
        del self._terminal[task_id]
        self._emit(TaskUpdate("removed"))
        return True

    def _clear_terminal(self, session_id: str) -> None:
        removed = [key for key, event in self._terminal.items() if event.session_id == session_id]
        for key in removed:
            del self._terminal[key]

    def set_task_completed_callback(self, callback: ToolTaskCompletedCallback | None) -> None:
        """Register the framework receiver used for subsequent calls."""
        self._callback = callback

    @staticmethod
    def _foreground_wait(tool: Tool, policy: ToolBackgroundConfig, inputs: dict[str, Any]) -> float | None:
        if background_request_value(tool, inputs) is True:
            return 0.0
        if not policy.allow_auto_background or not process_tree_ownership_enabled():
            return None
        threshold = policy.auto_background_after_ms
        return threshold / 1000 if threshold is not None and threshold > 0 else None

    def background_timeout(self, tool: Tool, inputs: dict[str, Any]) -> float | None:
        """Return a managed deadline only when the tool can be handed off."""
        card = tool.card
        if self._callback is None or not card.background.allow_background:
            return None
        policy = self.registry.get_policy(card.name)
        if policy is None:
            return None
        if self._foreground_wait(tool, policy, inputs) is None and not (
            self._manual and process_tree_ownership_enabled()
        ):
            return None
        resolve_timeout = getattr(tool, "get_background_timeout", None)
        return resolve_timeout(inputs) if callable(resolve_timeout) else None

    def _at_capacity(self, session_id: str) -> bool:
        return sum(
            run.task.session_id == session_id and (run.explicit or run.detached) and not run.handle.task.done()
            for run in self._runs.values()
        ) >= self._limit

    async def request_background(
        self, session_id: str, turn_id: str, tool_call_ids: list[str],
    ) -> dict[str, tuple[str, str | None]]:
        """Signal only this turn's live calls and await their actual handoff decision."""
        calls = {
            run.task.tool_call_id: run for run in self._runs.values()
            if run.task.session_id == session_id and run.task.origin_turn_id == turn_id
        }
        results = {}
        pending = {}
        manual_allowed = self._manual and bool(turn_id)
        for call_id in dict.fromkeys(tool_call_ids):
            run = calls.get(call_id)
            if not manual_allowed or run is None or run.discarded:
                results[call_id] = ("unavailable", None)
            elif run.detached:
                results[call_id] = ("already_backgrounded", run.task.task_id)
            elif run.handle.task.done() or run.handle.shell.command_finished:
                results[call_id] = ("finished", None)
            elif run.detach_signal is None:
                results[call_id] = ("unavailable", None)
            else:
                if run.handoff is None:
                    run.handoff = asyncio.get_running_loop().create_future()
                    run.detach_signal.set_result(None)
                pending[call_id] = (run, run.handoff)
        for call_id, (run, decision) in pending.items():
            status = await asyncio.shield(decision)
            results[call_id] = (status, run.task.task_id if status == "backgrounded" else None)
        return results

    async def _should_detach(self, run: _Run, foreground_wait: float | None, hard_deadline: float) -> bool:
        task, shell = run.handle.task, run.handle.shell
        await asyncio.wait((task, shell.started), return_when=asyncio.FIRST_COMPLETED)
        if run.discarded or task.cancelled():
            raise asyncio.CancelledError
        if not shell.started.done() or shell.started.cancelled():
            return False

        clock = asyncio.get_running_loop().time
        run.task = replace(run.task, started_at=shell.started_at)
        if run.explicit:
            # Keep the receipt even for a fast explicit command, unless it timed out.
            return task.result()[1] != "timed_out" if task.done() else clock() < hard_deadline

        deadline = shell.started.result() + foreground_wait if foreground_wait else hard_deadline
        manual = self._manual and run.task.origin_turn_id and process_tree_ownership_enabled()
        if deadline >= hard_deadline and not manual:
            return False
        sid = run.task.session_id
        if manual and not task.done() and not shell.command_finished:
            run.detach_signal = asyncio.get_running_loop().create_future()
            self._emit(TaskUpdate("candidate"))
        while not task.done() and not shell.command_finished:
            if run.discarded:
                raise asyncio.CancelledError
            now = clock()
            if now >= hard_deadline:
                return False
            if run.handoff is not None:
                if not self._at_capacity(sid):
                    return True
                # A refused manual handoff must leave the original foreground wait intact.
                run.handoff.set_result("at_capacity")
                run.handoff = None
                run.detach_signal = asyncio.get_running_loop().create_future()
            if now >= deadline:
                return True
            wait_for = (task, run.detach_signal) if run.detach_signal is not None else (task,)
            await asyncio.wait(wait_for, timeout=min(deadline, hard_deadline) - now,
                               return_when=asyncio.FIRST_COMPLETED)
        return False

    @staticmethod
    async def _invoke(
        tool: Tool, inputs: dict[str, Any], context: ToolExecutionContext,
        shell: ManagedShellRun, hard_deadline: float, tool_call_id: str,
    ) -> tuple[ToolOutput, TaskStatus]:
        token = _current.set((tool.card, asyncio.current_task(), _Invocation(context.cwd, shell)))
        try:
            with execution_environment_scope(context.execution_env):
                # The host guard belongs to the invocation task, which may outlive the receipt.
                async with tool_execution_context(
                    tool_name=tool.card.name, inputs=inputs, session=context.session, tool_call_id=tool_call_id,
                ):
                    kwargs = context.invoke_kwargs or {"session": context.session}
                    remaining = hard_deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        raise TimeoutError
                    with anyio.fail_after(remaining):
                        result = await tool.invoke(inputs, **kwargs)
            return result, "completed" if result.success else "failed"
        except TimeoutError:
            error = f"execution timeout after {context.hard_timeout:g} seconds"
            return ToolOutput(success=False, error=error), "timed_out"
        except Exception as exc:
            return ToolOutput(success=False, error=str(exc) or type(exc).__name__), "failed"
        finally:
            _current.reset(token)

    async def execute(
        self,
        tool: Tool,
        inputs: dict[str, Any],
        exec_ctx: ToolExecutionContext,
        *,
        origin_turn_id: str,
        tool_call_id: str,
    ) -> ToolOutput:
        """Run once; return the original result or transfer the same handle."""
        callback = self._callback
        policy = self.registry.get_policy(tool.card.name)
        if callback is None or policy is None or self.background_timeout(tool, inputs) is None:
            return ToolOutput(success=False, error="Background execution is unavailable.")
        foreground_wait = self._foreground_wait(tool, policy, inputs)
        session_id = exec_ctx.session.get_session_id()
        explicit = foreground_wait == 0
        if explicit and self._at_capacity(session_id):
            return ToolOutput(success=False, error=_CAPACITY_ERROR)
        command = str(inputs.get("command") or "")
        description = inputs.get("description")
        label = description if isinstance(description, str) and description else command.partition("\n")[0]
        identity = ToolTask(
            f"bg_{uuid4().hex}", session_id, self._generations.get(session_id, 0),
            tool.card.name, tool_call_id, origin_turn_id, label[:60] or tool.card.name, command=command,
            background_hint_after_ms=policy.background_hint_after_ms,
        )
        shell = ManagedShellRun(policy.excerpt_max_chars, keep_foreground_output=not explicit)
        hard_deadline = asyncio.get_running_loop().time() + exec_ctx.hard_timeout
        task = asyncio.create_task(self._invoke(tool, inputs, exec_ctx, shell, hard_deadline, tool_call_id))
        run = _Run(identity, ToolExecutionHandle(task, shell), callback, explicit=explicit)
        self._runs[identity.task_id] = run
        task.add_done_callback(lambda finished: self._finished(run, finished))
        try:
            try:
                detach = await self._should_detach(run, foreground_wait, hard_deadline)
            finally:
                if run.detach_signal is not None:
                    run.detach_signal = None
                    if run.task.run_generation == self._generations.get(session_id, 0):
                        self._emit(TaskUpdate("withdrawn"))
            if not detach:
                if run.handoff is not None:
                    run.handoff.set_result("finished")
                await asyncio.wait((task,))
                if run.discarded:
                    raise asyncio.CancelledError
                return task.result()[0]

            if not explicit and self._at_capacity(session_id):
                return ToolOutput(success=False, error=_CAPACITY_ERROR)

            # No await between the decision and ownership transfer. The turn
            # owns all cleanup until this point, including a capacity rejection.
            shell.discard_foreground_output()
            run.detached = True
            self._record_state(run)
            if run.handoff is not None:
                run.handoff.set_result("backgrounded")
            self._publish_if_ready(run)
            return BackgroundLaunch(
                success=True,
                task_id=identity.task_id,
                data={"status": "running", "pending": True, "background_task_id": identity.task_id},
            )
        finally:
            if not run.detached:
                if run.handoff is not None and not run.handoff.done():
                    run.handoff.set_result("unavailable")
                run.discarded = True
                run.handle.cancel()
                try:
                    await wait_for_cleanup(asyncio.gather(task, return_exceptions=True))
                finally:
                    shell.started.cancel()
                    self._runs.pop(identity.task_id, None)

    def _record_state(self, run: _Run) -> None:
        """Record a terminal row once, independently of later notification retirement."""
        sid = run.task.session_id
        if run.task.run_generation != self._generations.get(sid, 0):
            return
        if run.completion is not None:
            self._terminal[run.task.task_id] = run.completion
            if len(self._terminal) > _TERMINAL_CACHE_SIZE:
                self._terminal.popitem(last=False)
        self._emit(TaskUpdate("task"))

    def _finished(self, run: _Run, task: asyncio.Task[tuple[ToolOutput, TaskStatus]]) -> None:
        """Consume the task result even when the caller stopped waiting."""
        if task.cancelled():
            status, error = "cancelled", None
        else:
            result, status = task.result()
            error = result.error
        if self._runs.get(run.task.task_id) is not run or run.completion is not None:
            return
        shell = run.handle.shell
        excerpt, truncated = shell.excerpt()
        identity = run.task
        run.completion = ToolTaskCompleted(
            identity.task_id, identity.session_id, identity.run_generation, identity.tool_name,
            identity.tool_call_id, identity.origin_turn_id, identity.label,
            status, shell.exit_code, error, excerpt, truncated,
            command=identity.command, started_at=shell.started_at, elapsed_ms=run.elapsed_ms(),
        )
        if run.detached:
            self._record_state(run)
        if status == "cancelled" and not run.handle.stopping:
            # Cancellation outside the task controls is not a user stop.
            self._retire(run)
        else:
            self._publish_if_ready(run)

    def _publish_if_ready(self, run: _Run) -> None:
        event = run.completion
        if event is None or run.delivery is not None:
            return
        if run.detached and run.receipt_written and not run.discarded:
            run.delivery = asyncio.create_task(self._deliver(run, event))

    async def _deliver(self, run: _Run, event: ToolTaskCompleted) -> None:
        try:
            if run.discarded or event.run_generation != self._generations.get(event.session_id, 0):
                return
            callback_result = run.callback(event)
            if inspect.isawaitable(callback_result):
                await callback_result
        except Exception:
            logger.exception("Background tool completion callback failed for %s", event.task_id)
        finally:
            if not run.discarded:
                self._retire(run)

    def _retire(self, run: _Run) -> None:
        # Archiving happens at completion. Retiring a handle must never restore a deleted row.
        if self._runs.get(run.task.task_id) is run:
            self._runs.pop(run.task.task_id)

    def get_task(self, task_id: str) -> ToolTask | ToolTaskCompleted | None:
        """Return a detached task or its retained completion snapshot."""
        run = self._runs.get(task_id)
        if run is not None and run.detached:
            return run.completion or run.task
        return self._terminal.get(task_id)

    def list_running_tasks(self, session_id: str) -> list[ToolTask]:
        """List only live detached jobs in this session."""
        return [
            run.task for run in self._runs.values()
            if run.detached and run.task.session_id == session_id and not run.handle.task.done()
        ]

    async def wait(self, task_id: str) -> ToolTaskCompleted | None:
        """Observe completion without owning the execution or acknowledging a receipt."""
        run = self._runs.get(task_id)
        if run is not None and run.detached:
            await asyncio.wait((run.handle.task,))
            self._finished(run, run.handle.task)
            return run.completion
        return self._terminal.get(task_id)

    def has_detached_work(self, session_id: str) -> bool:
        """A compatible reader can stay open while a completion is outstanding."""
        return any(run.detached and not run.discarded and run.task.session_id == session_id
                   for run in self._runs.values())

    def unwritten_receipts(self, session_id: str, turn_id: str) -> list[ToolTask]:
        """Find detached calls whose receipts this turn still has to settle."""
        receipts = []
        for run in self._runs.values():
            if run.task.session_id != session_id or run.task.origin_turn_id != turn_id:
                continue
            if run.detached and not run.receipt_written and not run.discarded:
                receipts.append(run.task)
        return receipts

    def mark_receipt_written(self, task_id: str) -> None:
        """Acknowledge success from the actual context writer, not from invoke."""
        run = self._runs.get(task_id)
        if run is not None and run.detached and not run.discarded:
            run.receipt_written = True
            self._publish_if_ready(run)

    async def discard_receipt(self, task_id: str) -> None:
        """Cancel and discard when the host knows the receipt was never written."""
        run = self._runs.get(task_id)
        if run is not None and run.detached and not run.receipt_written:
            await self._stop((run,))

    async def cancel_task(self, task_id: str) -> CancelResult:
        """Stop one detached task and report cancellation once its receipt is written."""
        run = self._runs.get(task_id)
        if run is None or not run.detached:
            return "already_terminal" if task_id in self._terminal else "not_found"
        if run.handle.task.done() or run.discarded or run.handle.shell.command_finished:
            # The process may already have exited while its final cleanup is still pending.
            if not run.handle.task.done():
                await asyncio.wait((run.handle.task,))
            return "already_terminal"
        # Unlike session teardown, a user stop keeps the receipt and completion callback.
        run.handle.cancel()
        await wait_for_cleanup(asyncio.gather(run.handle.task, return_exceptions=True))
        return "cancelled" if run.handle.task.cancelled() else "already_terminal"

    async def abort_turn(self, session_id: str, origin_turn_id: str | None = None) -> None:
        """Cancel only executions still owned by the foreground turn."""
        foreground = []
        for run in self._runs.values():
            if run.detached or run.task.session_id != session_id:
                continue
            if origin_turn_id is None or run.task.origin_turn_id == origin_turn_id:
                foreground.append(run)
        await self._stop(tuple(foreground))

    async def terminate_session(self, session_id: str) -> None:
        """Invalidate the generation and stop all foreground and detached executions."""
        self._generations[session_id] = self._generations.get(session_id, 0) + 1
        self._clear_terminal(session_id)
        await self._stop(tuple(run for run in self._runs.values() if run.task.session_id == session_id))

    async def _stop(self, runs: tuple[_Run, ...]) -> None:
        pending = []
        for run in runs:
            run.discarded = True
            run.handle.cancel()
            pending.append(run.handle.task)
            # A callback can call terminate_session itself; do not await itself.
            if run.delivery is not None and run.delivery is not asyncio.current_task():
                run.delivery.cancel()
                pending.append(run.delivery)
        if pending:
            try:
                await wait_for_cleanup(asyncio.gather(*pending, return_exceptions=True))
            finally:
                for run in runs:
                    self._retire(run)
