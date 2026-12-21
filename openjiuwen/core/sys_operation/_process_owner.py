# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""OS ownership for a shell execution, independent of its command's lifetime."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Protocol


class ProcessOwner(Protocol):
    """Own processes until explicitly stopped or the execution group is empty."""

    def spawn_options(self) -> dict[str, Any]:
        ...

    def attach(self, pid: int) -> None:
        ...

    def start(self) -> None:
        ...

    def is_empty(self) -> bool:
        ...

    def close_verified(self) -> None:
        """Terminate and verify all live members have exited."""
        ...

    def close(self) -> None:
        ...


def _posix_members(group: int) -> set[int]:
    """Return live group members; inability to inspect must not mean empty.

    A stat that cannot be read does not invalidate the scan: guardian group
    members are same-uid descendants whose stat is always readable, so an
    unreadable entry cannot be a member (sandboxed procfs lists foreign
    processes whose stat is denied).
    """
    members = set()
    if sys.platform.startswith("linux"):
        with os.scandir("/proc") as entries:
            for entry in entries:
                if not entry.name.isdigit():
                    continue
                try:
                    # comm may contain non-UTF-8 bytes and embedded parentheses.
                    fields = (Path(entry.path) / "stat").read_bytes().rpartition(b")")[2].split()
                    if len(fields) < 3:
                        raise ValueError("missing process state or group")
                    pid, pgid = int(entry.name), int(fields[2])
                except (FileNotFoundError, ProcessLookupError):
                    continue  # A process exited between listing and reading its status.
                except PermissionError:
                    # The entry belongs to a foreign (sandboxed) process and
                    # cannot be a member of this group; skipping keeps reaping
                    # alive instead of leaking the guardian forever.
                    continue
                except ValueError as exc:
                    # Unknown membership must not turn a partial scan into "empty".
                    raise OSError(f"Cannot inspect process {entry.name}: invalid procfs stat") from exc
                if pgid == group and fields[0] not in {b"Z", b"X"}:
                    members.add(pid)
        return members

    # macOS has no procfs. Request only fixed, numeric columns, never command text.
    try:
        output = subprocess.check_output(
            ["/bin/ps", "-axo", "pid=,pgid=,stat="], text=True, encoding="ascii", timeout=2,
        )
        if not output.strip():
            raise ValueError("ps returned no process rows")
        for line in output.splitlines():
            if not line.strip():
                continue
            pid, pgid, status = line.split()
            pid, pgid = int(pid), int(pgid)
            if pgid == group and not status.startswith(("Z", "X")):
                members.add(pid)
    except ValueError as exc:
        raise OSError("Cannot inspect process groups: invalid ps output") from exc
    return members


def loop_supports_process_group_kwarg() -> bool:
    """Return whether the running loop accepts create_subprocess_*(process_group=...).

    Python 3.11 added process_group to stdlib asyncio. uvloop's libuv backend
    still rejects it with "unexpected kwargs: process_group".
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return True
    return not type(loop).__module__.startswith("uvloop")


async def await_posix_process_group(pid: int, pgid: int, *, timeout: float = 2.0) -> None:
    """Establish or confirm process-group membership before treating spawn as owned.

    Used only when the event loop rejects process_group= (uvloop). Parent and
    child both attempt setpgid; either may win. Ownership must not begin until
    getpgid(pid) == pgid. A process that exits during the handoff is gone, so
    it cannot remain a live orphan outside the guardian group.
    """
    deadline = time.monotonic() + timeout
    last_error: OSError | None = None
    while True:
        try:
            if os.getpgid(pid) == pgid:
                return
        except ProcessLookupError:
            # Child already exited; nothing live remains outside the group.
            return
        try:
            os.setpgid(pid, pgid)
        except ProcessLookupError:
            return
        except OSError as exc:
            # PermissionError/EACCES: child already called setpgid or exec'd.
            last_error = exc
        else:
            try:
                if os.getpgid(pid) == pgid:
                    return
            except ProcessLookupError:
                return
        if time.monotonic() >= deadline:
            raise OSError(
                f"timed out waiting for pid {pid} to join process group {pgid}"
            ) from last_error
        await asyncio.sleep(0)


def wrap_posix_command(arguments: list[str], *, process_group: int | None = None) -> list[str]:
    """Detach the command's controlling terminal without leaving its owned group."""
    # A fresh interpreter avoids running Python preexec_fn in a threaded host.
    from openjiuwen.core.sys_operation._posix_command import JOIN_PROCESS_GROUP_FLAG

    launcher = str(Path(__file__).with_name("_posix_command.py").resolve())
    prefix = [sys.executable, "-I", "-S", launcher]
    if process_group is not None:
        prefix.extend([JOIN_PROCESS_GROUP_FLAG, str(process_group)])
    return [*prefix, *arguments]


class PosixProcessOwner:
    """Keep a group leader unreaped so its PGID cannot be reused by another task.

    The small guardian has no inherited command pipes. EOF on its private pipe
    also cleans the group when the SDK process exits, including abrupt exits.
    This owns ordinary shell descendants, not programs that deliberately leave
    their process group (those require a sandbox or cgroup containment).
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._closed = False
        self._empty_since: float | None = None
        self._guardian = subprocess.Popen(
            ["/bin/sh", "-c", (
                "trap 'trap \"\" TERM; kill -TERM -$$ 2>/dev/null; "
                "sleep 0.2; kill -KILL -$$ 2>/dev/null' 0; IFS= read -r _"
            )],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            # Commands spawned by the SDK can only join a group in its session.
            process_group=0,
        )

    def spawn_options(self) -> dict[str, Any]:
        return {"process_group": self._guardian.pid}

    @staticmethod
    def attach(pid: int) -> None:
        # Stdlib asyncio sets membership via process_group= before exec.
        # uvloop cannot; shell_operation awaits await_posix_process_group first.
        return None

    @staticmethod
    def start() -> None:
        return None

    def is_empty(self) -> bool:
        with self._lock:
            if self._closed:
                return True
            try:
                members = _posix_members(self._guardian.pid)
            except (OSError, subprocess.SubprocessError, ValueError):
                self._empty_since = None
                raise
            if members - {self._guardian.pid}:
                self._empty_since = None
                return False
            # procfs/ps enumeration is not an atomic snapshot. Require a quiet
            # interval before normal reaping so a fork/exit handoff is retained.
            now = time.monotonic()
            if self._empty_since is None:
                self._empty_since = now
            return now - self._empty_since >= 1

    def close(self) -> None:
        self._close(verify=False)

    def close_verified(self) -> None:
        self._close(verify=True)

    def _close(self, *, verify: bool) -> None:
        with self._lock:
            if self._closed:
                return
            # Do not poll/wait for the guardian before signalling: its unreaped
            # PID is what makes signalling this process group safe against reuse.
            try:
                os.killpg(self._guardian.pid, signal.SIGKILL)
            except ProcessLookupError:
                # The group is already gone; its guardian still needs reaping.
                pass
            except PermissionError:
                # Darwin may return EPERM for a group containing only unreaped zombies.
                # Preserve the denial if any member is live or membership is unknown.
                if _posix_members(self._guardian.pid):
                    raise
            if verify:
                # Retain the guardian PID until no live member of this group remains.
                deadline = time.monotonic() + 3
                while _posix_members(self._guardian.pid):
                    if time.monotonic() >= deadline:
                        raise TimeoutError("shell process group is still running")
                    time.sleep(0.2)
            self._guardian.wait(timeout=3)
            if self._guardian.stdin is not None:
                self._guardian.stdin.close()
            self._closed = True


def create_process_owner() -> ProcessOwner | None:
    if os.name == "nt":
        from openjiuwen.core.sys_operation._windows_process_job import WindowsProcessJob

        return WindowsProcessJob()
    if os.getenv("JW_START_NEW_SESSION", "true").strip().lower() in {"0", "false", "no", "off"}:
        # Preserve the explicit opt-out; never signal the host's shared group.
        return None
    return PosixProcessOwner()
