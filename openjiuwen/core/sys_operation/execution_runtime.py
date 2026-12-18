"""Optional execution scope for one bound local agent turn."""
from __future__ import annotations

import asyncio
import contextvars
import os
import threading
import uuid
from contextlib import ExitStack, asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass, field

from openjiuwen.core.common.logging import sys_operation_logger

API_VERSION = 4
_DRAIN_TIMEOUT = 1.5


class ExecutionBusyError(RuntimeError):
    """A previous execution still owns work in this session."""


class ExecutionScopeExpired(RuntimeError):
    """A Harness scheduler task can no longer enter its bound turn."""


@dataclass(frozen=True)
class ExecutionContext:
    workspace: str
    session_id: str
    turn_id: str
    task_id: str


@dataclass(frozen=True)
class ProcessLaunch:
    args: tuple
    shell: bool
    options: dict


@dataclass
class _Turn:
    context: ExecutionContext
    middlewares: tuple
    leases: ExitStack = field(default_factory=ExitStack)
    bindings: dict = field(default_factory=dict)
    pending: set[asyncio.Future] = field(default_factory=set)
    task_ids: set[str] = field(default_factory=set)
    error: BaseException | None = None
    lock: object = field(default_factory=threading.RLock)
    closing: bool = False
    closed: bool = False

    def binding(self, name, middleware):
        with self.lock:
            if name not in self.bindings:
                self.bindings[name] = middleware.begin(self.context)
            return self.bindings[name]


class ExecutionRuntime:
    def __init__(self):
        self._current = contextvars.ContextVar("jiuwen_execution", default=None)
        self._middlewares = {}
        self._gates: dict[tuple[str, str], asyncio.Future[None]] = {}
        self._tasks = {}
        self._lock = threading.RLock()

    def register(self, name, middleware, *, lease=None):
        """Bind on first use via begin(context), then call worker or process for each operation.

        Only initialized bindings receive end(context, binding, error). A request can
        therefore reserve a session without starting any middleware operations.
        An optional lease keeps the provider available for the entire scope.
        """
        with self._lock:
            self._middlewares[name] = (middleware, lease)

    def unregister(self, name):
        with self._lock:
            self._middlewares.pop(name, None)

    def has_middlewares(self):
        with self._lock:
            return bool(self._middlewares)

    def _active_turn(self):
        turn = self._current.get()
        return turn if turn is not None and not turn.closed else None

    def context(self, *, require_open=False):
        turn = self._admitted_turn() if require_open else self._active_turn()
        return turn.context if turn is not None else None

    def _admitted_turn(self):
        turn = self._current.get()
        if turn is not None and turn.closed:
            raise RuntimeError("Execution turn has ended")
        return turn

    def _end_turn(self, key, turn):
        try:
            with turn.leases:
                for name, middleware in turn.middlewares:
                    if name in turn.bindings:
                        try:
                            middleware.end(turn.context, turn.bindings[name], turn.error)
                        except Exception:
                            sys_operation_logger.exception("Execution middleware cleanup failed: %s", name)
        finally:
            with self._lock:
                for task_id in turn.task_ids:
                    if self._tasks.get(task_id) is turn:
                        self._tasks.pop(task_id)
                retired = self._gates.pop(key)
            retired.set_result(None)

    @staticmethod
    def _start_drain(turn):
        drain = asyncio.get_running_loop().create_future()
        failure = None

        def collect(jobs, completed):
            nonlocal failure
            if failure is None:
                failure = next((error for error in completed.result() if isinstance(error, BaseException)), None)
            turn.pending.difference_update(jobs)
            if turn.pending:
                wait_pending()
            else:
                turn.closed = True
                drain.set_result(failure)

        def wait_pending():
            jobs = tuple(turn.pending)
            batch = asyncio.gather(*jobs, return_exceptions=True)
            batch.add_done_callback(lambda completed: collect(jobs, completed))

        wait_pending()
        return drain

    async def _close_turn(self, key, turn, body_failed):
        turn.closing = True
        if not turn.pending:
            turn.closed = True
            self._end_turn(key, turn)
            return
        drain = self._start_drain(turn)

        def finish(completed):
            failure = completed.result()
            if turn.error is None:
                turn.error = failure
            self._end_turn(key, turn)
            if failure is not None and turn.error is failure:
                with suppress(Exception):
                    sys_operation_logger.warning("An execution operation failed during cleanup: %s", failure)

        handed_off = True
        try:
            if not body_failed:
                done, _ = await asyncio.wait({drain}, timeout=_DRAIN_TIMEOUT)
                if done:
                    handed_off = False
                    finish(drain)
                else:
                    with suppress(Exception):
                        sys_operation_logger.warning("Execution cleanup is still finishing in the background")
        except asyncio.CancelledError as exc:
            self.record_error(exc)
            raise
        finally:
            if handed_off:
                # Pending native writes retain exclusive access after the caller stops waiting.
                drain.add_done_callback(finish)

    @asynccontextmanager
    async def request(self, workspace, session_id, turn_id, *, task_id=None, wait_timeout=0):
        """Reserve a local session until the current execution finishes.

        Await the result of every bound Harness round before leaving this scope.
        A positive wait_timeout allows waiting for another turn on this event loop.
        """
        workspace = os.path.realpath(workspace)
        key = (workspace, session_id)
        current = self.context()
        if current is not None and (current.workspace, current.session_id) == key:
            raise RuntimeError("Recursive execution request for the same session")
        context = ExecutionContext(
            workspace, session_id, turn_id or uuid.uuid4().hex, task_id or uuid.uuid4().hex,
        )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_timeout
        while True:
            with self._lock:
                active = self._gates.get(key)
                if active is None:
                    with ExitStack() as leases:
                        providers = []
                        for name, (middleware, lease) in self._middlewares.items():
                            if lease is not None:
                                leases.enter_context(lease())
                            providers.append((name, middleware))
                        turn = _Turn(context, tuple(providers), leases.pop_all())
                    self._gates[key] = loop.create_future()
                    break
            remaining = deadline - loop.time()
            if remaining <= 0 or active.get_loop() is not loop:
                raise ExecutionBusyError("Previous execution is still finishing. Retry when it completes.")
            await asyncio.wait({active}, timeout=remaining)
        token = self._current.set(turn)
        body_failed = False
        try:
            if task_id is not None:
                self.bind_task(task_id)
            yield context
        except BaseException as exc:
            body_failed = True
            self.record_error(exc)
            raise
        finally:
            try:
                await self._close_turn(key, turn, body_failed)
            finally:
                self._current.reset(token)

    def bind_task(self, task_id):
        """Bind a Harness round's scheduler task to the current execution."""
        turn = self._admitted_turn()
        if turn is not None:
            with self._lock:
                self._tasks[task_id] = turn
                turn.task_ids.add(task_id)

    def task_is_bound(self, task_id):
        turn = self._current.get()
        return turn is not None and task_id in turn.task_ids

    @contextmanager
    def task_scope(self, task_id, session, *, required=False):
        """Re-enter a live local turn from its own Harness scheduler task."""
        with self._lock:
            turn = self._tasks.get(task_id)
        if turn is None or turn.context.session_id != session.get_session_id():
            if required:
                raise ExecutionScopeExpired("Execution turn has ended")
            yield
            return
        if turn.closing:
            raise ExecutionScopeExpired("Execution turn has ended")
        step = asyncio.get_running_loop().create_future()
        turn.pending.add(step)
        token = self._current.set(turn)
        try:
            yield
        finally:
            self._current.reset(token)
            turn.pending.discard(step)
            step.set_result(None)

    def submit_file_io(self, function, /, *args, lock_stack=None, **kwargs):
        turn = self._admitted_turn()
        if turn is None:
            return None

        def call():
            with ExitStack() as stack:
                for name, middleware in turn.middlewares:
                    stack.enter_context(middleware.worker(turn.context, turn.binding(name, middleware)))
                return function(*args, **kwargs)

        loop = asyncio.get_running_loop()
        thread_context = contextvars.copy_context()
        if lock_stack is None:
            job = loop.run_in_executor(None, thread_context.run, call)
        else:
            locks = lock_stack.pop_all()

            async def write_and_unlock():
                async with locks:
                    native_job = loop.run_in_executor(None, thread_context.run, call)
                    # On event-loop shutdown this owner must outlive the native write.
                    while not native_job.done():
                        try:
                            return await asyncio.shield(native_job)
                        except asyncio.CancelledError:
                            continue
                    return native_job.result()

            job = asyncio.create_task(write_and_unlock())
        turn.pending.add(job)
        return job

    def complete_file_io(self, job):
        turn = self._current.get()
        if turn is not None:
            turn.pending.discard(job)

    def record_error(self, error: BaseException) -> None:
        """Keep the first execution error, with cancellation taking precedence."""
        turn = self._current.get()
        if turn is not None and (turn.error is None or isinstance(error, asyncio.CancelledError)):
            turn.error = error

    def prepare_process(self, launch):
        """Give the native middleware access to a local Bash launch."""
        turn = self._admitted_turn()
        if turn is not None:
            for name, middleware in turn.middlewares:
                launch = middleware.process(turn.context, turn.binding(name, middleware), launch)
                if not isinstance(launch, ProcessLaunch):
                    raise TypeError("Execution middleware must return a ProcessLaunch")
        return launch


runtime = ExecutionRuntime()
