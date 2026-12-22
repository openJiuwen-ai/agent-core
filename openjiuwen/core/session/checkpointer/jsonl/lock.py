# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""Cross-platform, non-blocking, exclusive single-writer lock for one session.

The lock lives on a dedicated ``<session_id>.lock`` file (never on the
``.jsonl`` data file, so Windows can still rename/replace the data file during
rotation). Its lifetime is bound to the OS file handle: it is released when
:meth:`SessionFileLock.release` closes the handle, or automatically by the OS
when the process exits or is killed. Whether the lock is held is decided only
by whether :meth:`acquire` succeeds -- never by the existence of the file.

This is a Level-1 guard against opening the same session twice; it is not a
distributed lock.
"""

import errno
import os
import sys
from pathlib import Path
from typing import Self

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl


class SessionLockConflictError(RuntimeError):
    """Raised when the session lock is already held by another handle/process."""

    def __init__(self, session_id: str, lock_path: Path, reason: str = "") -> None:
        self.session_id = session_id
        self.lock_path = Path(lock_path)
        message = f"session {session_id!r} is already opened by another writer (lock: {self.lock_path})"
        if reason:
            message = f"{message}: {reason}"
        super().__init__(message)


class SessionFileLock:
    """Non-blocking exclusive lock on ``lock_path``; usable as a context manager."""

    def __init__(self, lock_path: Path, session_id: str) -> None:
        self._lock_path = Path(lock_path)
        self._session_id = session_id
        self._fd: int | None = None

    @property
    def lock_path(self) -> Path:
        return self._lock_path

    @property
    def held(self) -> bool:
        return self._fd is not None

    def acquire(self) -> None:
        """Take the lock or raise :class:`SessionLockConflictError` immediately (never blocks)."""
        if self._fd is not None:
            raise SessionLockConflictError(self._session_id, self._lock_path, "already held by this lock object")
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0)
        fd = os.open(self._lock_path, flags, 0o600)
        try:
            self._lock_fd(fd)
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd

    def release(self) -> None:
        """Release the lock and close the handle; idempotent. The lock file itself is kept."""
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            self._unlock_fd(fd)
        finally:
            os.close(fd)

    def __enter__(self) -> Self:
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()

    # -- platform specific -------------------------------------------------

    if sys.platform == "win32":

        def _lock_fd(self, fd: int) -> None:
            # A byte must exist to be lockable; the lock region is byte 0.
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"0")
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise SessionLockConflictError(self._session_id, self._lock_path) from exc

        def _unlock_fd(self, fd: int) -> None:
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                # Closing the handle drops the lock anyway.
                pass

    else:

        def _lock_fd(self, fd: int) -> None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise SessionLockConflictError(self._session_id, self._lock_path) from exc
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                    raise SessionLockConflictError(self._session_id, self._lock_path) from exc
                raise

        def _unlock_fd(self, fd: int) -> None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
