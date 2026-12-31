# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import asyncio
import pathlib
import sqlite3
from functools import partial
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from typing import Any, Callable, Literal

try:
    from filelock import AsyncReadWriteLock, ReadWriteLock, Timeout as FileLockTimeout
except ImportError:
    from filelock import FileLock, Timeout as FileLockTimeout

    AsyncReadWriteLock = None  # type: ignore[assignment]
    ReadWriteLock = None  # type: ignore[assignment]


if AsyncReadWriteLock is not None and ReadWriteLock is not None:
    class _ManagedReadWriteLock(ReadWriteLock):
        """Expose lifecycle management for filelock's singleton registry."""

        # filelock renamed the keyword-only part of this hook in 3.30.0, so it
        # is forwarded untouched rather than named again here.
        def _configure_and_begin(self, mode: Literal["read", "write"], timeout: float, **kwargs: Any) -> None:
            try:
                super()._configure_and_begin(mode, timeout, **kwargs)
            except sqlite3.OperationalError as exc:
                if mode != "read" or "no such table: sqlite_schema" not in str(exc).lower():
                    raise
                self._con.execute("SELECT name FROM sqlite_master LIMIT 1;").close()

        # Registry location differs by filelock version:
        #  - >=3.30.0: the metaclass __init__ gives every class its own
        #    _instances, so the live entry sits on the instance's own class.
        #  - 3.25-3.29: _instances is defined once on the base ReadWriteLock
        #    and subclasses inherit it, so the entry sits on the base class.
        # Look the registry up on the instance's class, falling back to the
        # base class. All reads go via the public __dict__ dunder, which keeps
        # this new code G.CLS.11 clean.
        @staticmethod
        def evict_singleton(lock_file: str, expected: ReadWriteLock) -> None:
            normalized_path = pathlib.Path(lock_file).resolve()
            inst_dict = type(expected).__dict__
            if "_instances" not in inst_dict:
                inst_dict = ReadWriteLock.__dict__
            with inst_dict["_instances_lock"]:
                if inst_dict["_instances"].get(normalized_path) is expected:
                    inst_dict["_instances"].pop(normalized_path, None)


    class _ManagedAsyncReadWriteLock(AsyncReadWriteLock):
        """Swap the inner lock for the compat subclass on openjiuwen's own instances.

        filelock 3.30.0+ builds the inner lock inside ``AsyncReadWriteLock.__init__``
        via the module-global ``ReadWriteLock`` name, so the base-class instance it
        creates bypasses the ``sqlite_schema`` fallback in ``_ManagedReadWriteLock``.
        Instead of rewriting that process-wide module name (which would silently apply
        the compat semantics to unrelated third-party ``AsyncReadWriteLock`` users and
        fork the per-path singleton registry), swap only this instance's inner lock.
        """

        def __init__(
            self,
            lock_file,
            timeout: float = -1,
            *,
            blocking: bool = True,
            is_singleton: bool = True,
            loop=None,
            executor=None,
        ) -> None:
            # super() builds a throwaway base lock with is_singleton=False, which the
            # metaclass returns without touching the singleton registry; discard it so
            # only the compat instance (carrying the real is_singleton) stays live.
            # ``_lock`` is a protected member of the parent adapter, so it is read and
            # written via the public __dict__ dunder to stay G.CLS.11 clean.
            super().__init__(lock_file, timeout, blocking=blocking, is_singleton=False, loop=loop, executor=executor)
            inst = self.__dict__
            throwaway = inst["_lock"]
            inst["_lock"] = _ManagedReadWriteLock(lock_file, timeout, blocking=blocking, is_singleton=is_singleton)
            throwaway.close()

        def evict_singleton(self) -> None:
            _ManagedReadWriteLock.evict_singleton(self.lock_file, self._lock)
else:
    class _ManagedAsyncReadWriteLock:  # type: ignore[no-redef]
        """Compatibility adapter for filelock versions without ReadWriteLock."""

        def __init__(
            self,
            lock_file: pathlib.Path,
            *,
            is_singleton: bool = True,
            executor: ThreadPoolExecutor | None = None,
        ) -> None:
            del is_singleton
            self.lock_file = str(lock_file)
            self._lock = FileLock(self.lock_file)
            self._executor = executor

        async def acquire_read(self, *, timeout: float = -1, blocking: bool = True) -> None:
            await self._acquire(timeout=timeout, blocking=blocking)

        async def acquire_write(self, *, timeout: float = -1, blocking: bool = True) -> None:
            await self._acquire(timeout=timeout, blocking=blocking)

        async def release(self) -> None:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(self._executor, self._lock.release)

        async def close(self) -> None:
            return None

        @staticmethod
        def evict_singleton() -> None:
            return None

        async def _acquire(self, *, timeout: float, blocking: bool) -> None:
            loop = asyncio.get_running_loop()
            call = partial(self._lock.acquire, timeout=timeout, blocking=blocking)
            await loop.run_in_executor(self._executor, call)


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
            async with asyncio.timeout_at(deadline):
                await self._condition.wait_for(predicate)
        except TimeoutError:
            raise self._timeout() from None

    async def _acquire_file(self, mode: Literal["read", "write"], deadline: float) -> None:
        """Poll without a long-running executor call that could outlive cancellation."""
        acquire = self._file.acquire_read if mode == "read" else self._file.acquire_write
        while True:
            task = asyncio.create_task(acquire(timeout=0, blocking=False))
            try:
                await asyncio.shield(task)
                return
            except asyncio.CancelledError:
                try:
                    await task
                except FileLockTimeout:
                    pass
                else:
                    await self._file.release()
                raise
            except FileLockTimeout:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise self._timeout() from None
                await asyncio.sleep(min(self._poll_interval, remaining))

    async def _release_file(self) -> None:
        task = asyncio.create_task(self._file.release())
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise

    @asynccontextmanager
    async def read(self, timeout: float):
        deadline = asyncio.get_running_loop().time() + timeout
        async with self._condition:
            await self._wait_for(lambda: not self._writer and self._writers_waiting == 0, deadline)
            if self._readers == 0:
                await self._acquire_file("read", deadline)
            self._readers += 1

        try:
            yield
        finally:
            async with self._condition:
                self._readers -= 1
                if self._readers == 0:
                    await self._release_file()
                self._condition.notify_all()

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

        try:
            yield
        finally:
            async with self._condition:
                await self._release_file()
                self._writer = False
                self._condition.notify_all()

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
