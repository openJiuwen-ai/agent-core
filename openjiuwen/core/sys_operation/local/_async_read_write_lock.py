# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import asyncio
import os
import pathlib
import sqlite3
from concurrent import futures
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, suppress
from typing import Callable, Literal

from filelock import AsyncReadWriteLock, ReadWriteLock, Timeout as FileLockTimeout

from openjiuwen.core.common.logging import sys_operation_logger
from openjiuwen.core.sys_operation.local import _path_safety


class _ManagedReadWriteLock(ReadWriteLock):
    """Expose lifecycle management for filelock's singleton registry."""

    def reopen_connection(self) -> None:
        """Reopen the SQLite connection after it was closed underneath us."""
        old_con = self._con
        self._con = sqlite3.connect(self.lock_file, check_same_thread=False)
        if old_con is not None:
            try:
                old_con.close()
            except sqlite3.Error:
                pass

    def _configure_and_begin(
        self,
        mode: Literal["read", "write"],
        timeout: float,
        *,
        blocking: bool,
        start_time: float,
    ) -> None:
        # Production self-heal entry: the async adapter builds this subclass as
        # its inner lock (see _ManagedAsyncReadWriteLock.__init__), so every
        # Hybrid acquisition funnels through this override.
        try:
            super()._configure_and_begin(mode, timeout, blocking=blocking, start_time=start_time)
        except sqlite3.ProgrammingError as exc:
            if "closed database" not in str(exc).lower():
                raise
            # The cached connection was closed by idle cleanup (or any other
            # holder): reopen it and retry once so callers holding a stale
            # instance self-heal instead of failing permanently. Acquire fails
            # on the first PRAGMA before any lock-level state is mutated, so
            # the retry is safe.
            self.reopen_connection()
            super()._configure_and_begin(mode, timeout, blocking=blocking, start_time=start_time)
        except sqlite3.OperationalError as exc:
            if mode != "read" or "no such table: sqlite_schema" not in str(exc).lower():
                raise
            self._con.execute("SELECT name FROM sqlite_master LIMIT 1;").close()

    @classmethod
    def evict_singleton(cls, lock_file: str, expected: ReadWriteLock) -> None:
        """Detach ``expected`` from filelock's process-wide singleton registry.

        The registry is keyed by ``Path.resolve()`` of the lock file, so the
        lookup must use the same (resolved) view to hit the right entry.  Use
        the safe variant so a native resolution failure degrades to the
        lexical path instead of raising on the cleanup path; worst case the
        entry is not found and the singleton is left for later eviction.
        """
        normalized_path = _path_safety.safe_resolve(lock_file)
        with cls._instances_lock:
            if cls._instances.get(normalized_path) is expected:
                cls._instances.pop(normalized_path, None)


class _ManagedAsyncReadWriteLock(AsyncReadWriteLock):
    """Async adapter that builds the managed sync lock and adds singleton eviction."""

    def __init__(
        self,
        lock_file: str | os.PathLike[str],
        timeout: float = -1,
        *,
        blocking: bool = True,
        is_singleton: bool = True,
        loop: asyncio.AbstractEventLoop | None = None,
        executor: futures.Executor | None = None,
    ) -> None:
        # Mirrors AsyncReadWriteLock.__init__ but constructs the managed sync
        # lock so the connection-reopen fallback runs on the production path.
        # filelock 3.21+ reads these on every acquire; skipping super() without
        # them raises AttributeError (_fork_invalidated) and write_file fails.
        self._creator_pid = os.getpid()
        self._fork_invalidated = False
        self._closed = False
        self._lock: _ManagedReadWriteLock = _ManagedReadWriteLock(
            lock_file, timeout, blocking=blocking, is_singleton=is_singleton
        )
        self._loop = loop
        self._owns_executor = executor is None
        self._executor = executor or ThreadPoolExecutor(max_workers=1)

    def evict_singleton(self) -> None:
        _ManagedReadWriteLock.evict_singleton(self.lock_file, self._lock)


class HybridAsyncReadWriteLock:
    """Combine process-local task coordination with a cross-process file lock."""

    _poll_interval = 0.05

    def __init__(self, lock_file: pathlib.Path, *, is_singleton: bool = True):
        self._lock_file = lock_file
        self._is_singleton = is_singleton
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="openjiuwen-rwlock")
        self._file = _ManagedAsyncReadWriteLock(lock_file, is_singleton=is_singleton, executor=self._executor)
        self._condition = asyncio.Condition()
        self._readers = 0
        self._writer = False
        self._writers_waiting = 0
        self._closed = False

    @property
    def file_lock(self) -> AsyncReadWriteLock:
        return self._file

    def _timeout(self) -> FileLockTimeout:
        return FileLockTimeout(str(self._lock_file))

    def evict_singleton(self) -> None:
        """Detach this lock from filelock's process-wide singleton registry."""
        if not self._is_singleton:
            return

        self._file.evict_singleton()

    async def _wait_for(self, predicate: Callable[[], bool], deadline: float) -> None:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise self._timeout()
        try:
            await asyncio.wait_for(self._condition.wait_for(predicate), timeout=remaining)
        except asyncio.TimeoutError:
            raise self._timeout() from None

    async def _acquire_file(self, mode: Literal["read", "write"], deadline: float) -> None:
        """Poll without a long-running executor call that could outlive cancellation."""
        acquire = self._file.acquire_read if mode == "read" else self._file.acquire_write
        while True:
            task = asyncio.create_task(acquire(timeout=0, blocking=False))
            try:
                await asyncio.shield(task)
                return
            except asyncio.CancelledError as exc:
                async def settle_acquisition(acquisition=task) -> None:
                    try:
                        await acquisition
                    except FileLockTimeout:
                        return
                    await self._file.release()

                await self._finish_cleanup(settle_acquisition(), original_error=exc)
                raise
            except FileLockTimeout:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise self._timeout() from None
                await asyncio.sleep(min(self._poll_interval, remaining))

    async def _finish_cleanup(self, operation, *, original_error: BaseException | None = None) -> None:
        """清理完成后再传播取消。"""
        task = asyncio.create_task(operation)
        cancelled = False
        try:
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    cancelled = True
            task.result()
        except Exception:
            # 诊断失败也不能覆盖正在传播的业务异常或取消。
            with suppress(Exception):
                sys_operation_logger.exception("File lock cleanup failed: %s", self._lock_file)
            if original_error is None:
                raise
        finally:
            if cancelled:
                raise asyncio.CancelledError

    async def _release_guard(self, mode: Literal["read", "write"]) -> None:
        async with self._condition:
            if mode == "write" or self._readers == 1:
                await self._file.release()
            # 释放失败时保留占用标记，避免写者误入。
            if mode == "write":
                self._writer = False
            else:
                self._readers -= 1
            self._condition.notify_all()

    @asynccontextmanager
    async def read(self, timeout: float):
        deadline = asyncio.get_running_loop().time() + timeout
        async with self._condition:
            await self._wait_for(lambda: not self._writer and self._writers_waiting == 0, deadline)
            if self._readers == 0:
                await self._acquire_file("read", deadline)
            self._readers += 1

        error = None
        try:
            yield
        except BaseException as exc:
            error = exc
            raise
        finally:
            await self._finish_cleanup(self._release_guard("read"), original_error=error)

    @asynccontextmanager
    async def write(self, timeout: float):
        deadline = asyncio.get_running_loop().time() + timeout
        async with self._condition:
            self._writers_waiting += 1
            try:
                await self._wait_for(lambda: not self._writer and self._readers == 0, deadline)
            finally:
                self._writers_waiting -= 1
            await self._acquire_file("write", deadline)
            self._writer = True

        error = None
        try:
            yield
        except BaseException as exc:
            error = exc
            raise
        finally:
            await self._finish_cleanup(self._release_guard("write"), original_error=error)

    async def close(self) -> None:
        async with self._condition:
            if self._readers or self._writer:
                raise RuntimeError("Cannot close an active file lock")
            if self._closed:
                return
            self._closed = True
        try:
            await self._file.close()
        finally:
            self._executor.shutdown(wait=False, cancel_futures=True)
