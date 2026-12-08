# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""One session with revert per workspace at a time.

The scans around a tool call cannot tell who changed a file, so a second session
working in the same workspace would see its changes listed under the first
session's calls, and reverted with them. The first session to start a round holds
the workspace until it is released or its process ends.

Inside a process one lock holds the workspace, whichever manager made it: a host
may give each session its own manager. Across processes it is an exclusive
``flock`` on a file under the storage directory, which the operating system drops
when the process exits, even after a crash. Without ``fcntl`` (Windows) only the
in-process check applies.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

_HOLDING: dict[Path, "WorkspaceLock"] = {}
"""The lock holding each lock file's workspace in this process."""
_HOLDING_GUARD = threading.Lock()  # Sessions of one process may run on different threads.


class WorkspaceLock:
    """Holds one workspace for one session. Synchronous and quick; safe to call from async code."""

    def __init__(self, path: Path):
        self.path = path
        self._fd: int | None = None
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
        if fcntl is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                holder = os.read(fd, 200).decode(errors="replace").strip() or "unknown"
                os.close(fd)
                return f"another process already has revert on in this workspace ({holder})"
            os.ftruncate(fd, 0)
            os.write(fd, f"session {session_id}, pid {os.getpid()}".encode())
            self._fd = fd
        return None

    def release(self, session_id: str | None = None) -> bool:
        """Let the workspace go; with ``session_id``, only when that session holds it."""
        with _HOLDING_GUARD:
            if self.holder is None or (session_id is not None and session_id != self.holder):
                return False
            if self._fd is not None:
                os.close(self._fd)  # Closing the descriptor drops the flock.
                self._fd = None
            self.holder = None
            del _HOLDING[self.path]
            return True
