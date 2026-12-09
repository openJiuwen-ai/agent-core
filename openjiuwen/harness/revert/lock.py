# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""One session with revert per workspace at a time.

The scans around a tool call cannot tell who changed a file, so a second session
working in the same workspace would see its changes listed under the first
session's calls, and reverted with them. The first session to start a round holds
the workspace until it is released or its process ends.

Inside a process one lock holds the workspace, whichever manager made it: a host
may give each session its own manager. Across processes it is an exclusive lock
on a file under the storage directory (``flock``; on Windows ``LockFileEx``), which
the operating system drops when the process exits, even after a crash. Managers
with different storage directories do not see each other's locks.

A session that does not hold the workspace still runs its tools there. Each of its
calls that may change something is counted while it runs (:meth:`WorkspaceLock.other_call_started`),
so the holder can tell that a call of its own overlapped one: what that call's scans
saw may be the other session's. The count is per process, like the in-process hold.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import BinaryIO

import portalocker

from openjiuwen.harness.revert.objects import make_private_dir

_HOLDING: dict[Path, "WorkspaceLock"] = {}
"""The lock holding each lock file's workspace in this process."""
_HOLDING_GUARD = threading.Lock()  # Sessions of one process may run on different threads.


class _OtherCalls:
    """Calls that may change a workspace, made by sessions that do not hold it."""

    __slots__ = ("running", "started")

    def __init__(self) -> None:
        self.running = 0
        self.started = 0


_OTHERS: dict[Path, _OtherCalls] = {}
"""Per lock file, in this process: the other sessions' calls, which the holder's scans cannot tell apart."""

OtherCallsMark = tuple[int, int]
"""Other sessions' calls running, and started so far, at one moment."""


def overlapped(before: OtherCallsMark, after: OtherCallsMark) -> bool:
    """Whether another session's call ran at some time between two marks: one was running at the first,
    or one started since."""
    return before[0] > 0 or after[1] != before[1]


class WorkspaceLock:
    """Holds one workspace for one session. Synchronous and quick; safe to call from async code."""

    def __init__(self, path: Path):
        self.path = path
        self._file: BinaryIO | None = None
        self.holder: str | None = None
        """The session this lock holds the workspace for, if any."""

    def claim(self, session_id: str) -> str | None:
        """Hold the workspace for ``session_id``; return why not when another session holds it."""
        with _HOLDING_GUARD:
            holding = _HOLDING.get(self.path)
            if holding is self and self.holder == session_id:
                return None
            if holding is not None:
                return f"session {holding.holder} already has revert on in this workspace"
            refusal = self._lock_file(session_id)
            if refusal is None:
                self.holder = session_id
                _HOLDING[self.path] = self
            return refusal

    def _lock_file(self, session_id: str) -> str | None:
        """Hold the lock file, so another process does not record in the workspace."""
        try:
            make_private_dir(self.path.parent)
            file = os.fdopen(os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600), "r+b")
        except OSError as exc:
            return f"the workspace lock file {self.path} could not be opened: {exc}"
        try:
            portalocker.lock(file, portalocker.LOCK_EX | portalocker.LOCK_NB)
        except portalocker.exceptions.AlreadyLocked:
            holder = _read_holder(file)
            file.close()
            return f"another process already has revert on in this workspace ({holder})"
        except portalocker.exceptions.LockException as exc:
            file.close()
            return f"the workspace lock file {self.path} could not be locked: {exc}"
        try:
            file.truncate(0)
            file.write(f"session {session_id}, pid {os.getpid()}".encode())
            file.flush()
        except OSError:
            pass  # Only names the holder for others; the lock is held.
        self._file = file
        return None

    def other_call_started(self) -> None:
        """A session that does not hold the workspace starts a call that may change it."""
        with _HOLDING_GUARD:
            calls = _OTHERS.setdefault(self.path, _OtherCalls())
            calls.running += 1
            calls.started += 1

    def other_call_ended(self) -> None:
        """One call counted by :meth:`other_call_started` ended, or its round did."""
        with _HOLDING_GUARD:
            calls = _OTHERS.get(self.path)
            if calls is not None and calls.running > 0:
                calls.running -= 1

    def other_calls(self) -> OtherCallsMark:
        """The other sessions' calls in this workspace: how many run now, and how many started so far."""
        with _HOLDING_GUARD:
            calls = _OTHERS.get(self.path)
            return (calls.running, calls.started) if calls is not None else (0, 0)

    def release(self, session_id: str | None = None) -> bool:
        """Let the workspace go; with ``session_id``, only when that session holds it."""
        with _HOLDING_GUARD:
            if self.holder is None or (session_id is not None and session_id != self.holder):
                return False
            if self._file is not None:
                self._file.close()  # Closing the file drops the lock.
                self._file = None
            self.holder = None
            del _HOLDING[self.path]
            return True


def _read_holder(file: BinaryIO) -> str:
    """Who holds the lock, as its holder wrote it; Windows keeps a locked file from being read."""
    try:
        file.seek(0)
        return file.read(200).decode(errors="replace").strip() or "unknown"
    except OSError:
        return "unknown"
