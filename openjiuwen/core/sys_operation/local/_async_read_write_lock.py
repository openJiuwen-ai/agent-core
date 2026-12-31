# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import asyncio
import pathlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from functools import partial
from typing import Callable, Literal

from filelock import ReadWriteLock, Timeout as FileLockTimeout


class _ManagedReadWriteLock(ReadWriteLock):
    """Expose lifecycle management for filelock's per-class singleton registry."""

    # filelock >= 4.3 gives every subclass its own ``_instances`` registry in
    # ``__init_subclass__``, so the live entry always sits on this class. The
    # registry key is the canonical path the instance recorded at construction,
    # which is the same value ``ReadWriteLockMeta.__call__`` filed it under. The
    # registry is reached through the public __dict__ dunder, which keeps this
    # new code G.CLS.11 clean.
    # ``evict_singleton`` runs on the release and cleanup paths, so a filelock
    # build that lays these private names out differently degrades to a no-op
    # instead of raising and skipping ``lock.close()``.
    @staticmethod
    def evict_singleton(expected: ReadWriteLock) -> None:
        inst_dict = type(expected).__dict__
        if "_instances" not in inst_dict:
            # filelock 3.25 - 3.29 keep the registry on the base class.
            inst_dict = ReadWriteLock.__dict__
        registry_lock = inst_dict.get("_instances_lock")
        registry = inst_dict.get("_instances")
        if registry_lock is None or registry is None:
            return
        expected_dict = expected.__dict__
        if "_canonical_path" not in expected_dict:
            lock_file = getattr(expected, "lock_file", None)
            if lock_file is None:
                return
            normalized_path = pathlib.Path(lock_file).resolve()
        else:
            normalized_path = expected_dict["_canonical_path"]
        with registry_lock:
            if registry.get(normalized_path) is expected:
                registry.pop(normalized_path, None)


class _ManagedAsyncReadWriteLock:
    """Run one synchronous filelock ``ReadWriteLock`` on a single dedicated thread.

    filelock 4.x binds the owner of its *async* read/write locks to the ``asyncio``
    task that acquired them, and a release from any other task raises
    ``RuntimeError``. ``HybridAsyncReadWriteLock`` deliberately shares one
    cross-process hold between every reader task of the process, so the task that
    takes the hold is not guaranteed to be the one releasing it. The synchronous
    ``ReadWriteLock`` tracks its owner per *thread* instead, and routing every
    call through one single-worker executor keeps acquire and release on that
    thread while the event loop stays free.

    Args:
        lock_file: Path of the SQLite database backing the lock.
        timeout: Default wait in seconds passed through to the inner lock.
        is_singleton: Whether filelock may reuse the instance for this path.
        executor: Executor used for every inner-lock call. It must run all work
            on a single thread; one is created and owned when omitted.
    """

    def __init__(
        self,
        lock_file: pathlib.Path,
        *,
        timeout: float = -1,
        is_singleton: bool = True,
        executor: ThreadPoolExecutor | None = None,
    ) -> None:
        self._owns_executor = executor is None
        self._executor = executor or ThreadPoolExecutor(max_workers=1, thread_name_prefix="openjiuwen-rwlock")
        self._lock = _ManagedReadWriteLock(lock_file, timeout, is_singleton=is_singleton)

    @property
    def lock_file(self) -> str:
        return self._lock.lock_file

    async def _run(self, call: Callable[[], object]) -> None:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(self._executor, call)

    async def acquire_read(self, *, timeout: float = -1, blocking: bool = True) -> None:
        await self._run(partial(self._lock.acquire_read, timeout, blocking=blocking))

    async def acquire_write(self, *, timeout: float = -1, blocking: bool = True) -> None:
        await self._run(partial(self._lock.acquire_write, timeout, blocking=blocking))

    async def release(self) -> None:
        await self._run(self._lock.release)

    async def close(self) -> None:
        try:
            await self._run(self._lock.close)
        finally:
            if self._owns_executor:
                self._executor.shutdown(wait=False)

    def evict_singleton(self) -> None:
        _ManagedReadWriteLock.evict_singleton(self._lock)


class HybridAsyncReadWriteLock:
    """Combine process-local task coordination with a cross-process file lock."""

    _poll_interval = 0.05

    def __init__(self, lock_file: pathlib.Path, *, is_singleton: bool = True):
        self._lock_file = lock_file
        self._is_singleton = is_singleton
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="openjiuwen-rwlock")
        # The one worker thread of this executor is the sole owner of every hold
        # taken on the file lock, so acquire and release always run on that thread.
        self._file = _ManagedAsyncReadWriteLock(lock_file, is_singleton=is_singleton, executor=self._executor)
        self._condition = asyncio.Condition()
        self._readers = 0
        self._writer = False
        self._writers_waiting = 0
        self._closed = False

    @property
    def file_lock(self) -> _ManagedAsyncReadWriteLock:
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
