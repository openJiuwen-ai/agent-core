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

from openjiuwen.core.common.logging import sys_operation_logger
from openjiuwen.core.sys_operation._memory_cgroup import MemoryCgroup
from openjiuwen.core.sys_operation.config import ShellResourceLimits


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

    def memory_limit_exceeded(self) -> bool:
        """Report an OS out-of-memory event, also after close; never infer it from an exit code."""
        ...

    def close_verified(self) -> None:
        """Terminate and verify all live members have exited."""
        ...

    def close(self) -> None:
        ...


def _posix_members(group: int) -> set[int]:
    """Return live group members; inability to inspect must not mean empty."""
    members = set()
    # OHOS runs a Linux kernel with standard procfs, but its HNP Python port
    # reports sys.platform "ohos"; the BSD ps fallback fails there (toybox
    # rejects -axo), so the reaper's inspection would fail forever and every
    # guardian would leak.
    if sys.platform.startswith(("linux", "ohos")):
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


def wrap_posix_command(
    arguments: list[str],
    *,
    process_group: int | None = None,
    keep_terminal: bool = False,
    cgroup_procs: str | None = None,
    address_space_bytes: int | None = None,
) -> list[str]:
    """Detach the command's controlling terminal without leaving its owned group."""
    # A fresh interpreter avoids running Python preexec_fn in a threaded host.
    from openjiuwen.core.sys_operation._posix_command import (
        ADDRESS_SPACE_FLAG,
        JOIN_CGROUP_FLAG,
        JOIN_PROCESS_GROUP_FLAG,
        KEEP_TERMINAL_FLAG,
    )

    launcher = str(Path(__file__).with_name("_posix_command.py").resolve())
    prefix = [sys.executable, "-I", "-S", launcher]
    if process_group is not None:
        prefix.extend([JOIN_PROCESS_GROUP_FLAG, str(process_group)])
    if keep_terminal:
        prefix.append(KEEP_TERMINAL_FLAG)
    if cgroup_procs is not None:
        prefix.extend([JOIN_CGROUP_FLAG, cgroup_procs])
    if address_space_bytes is not None:
        prefix.extend([ADDRESS_SPACE_FLAG, str(address_space_bytes)])
    return [*prefix, *arguments]


class PosixProcessOwner:
    """Keep a group leader unreaped so its PGID cannot be reused by another task.

    The small guardian has no inherited command pipes. EOF on its private pipe
    also cleans the group when the SDK process exits, including abrupt exits.
    This owns ordinary shell descendants, not programs that deliberately leave
    their process group (those require a sandbox or cgroup containment).
    With a memory cgroup, such programs remain owned through its membership.
    """

    def __init__(self, memory_cgroup: MemoryCgroup | None = None) -> None:
        self._memory_cgroup = memory_cgroup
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

    @property
    def cgroup_procs(self) -> str | None:
        return self._memory_cgroup.procs_path if self._memory_cgroup is not None else None

    def memory_limit_exceeded(self) -> bool:
        with self._lock:
            return self._memory_cgroup is not None and self._memory_cgroup.oom_killed()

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
                if self._memory_cgroup is not None:
                    members |= self._memory_cgroup.members()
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
            if self._memory_cgroup is not None:
                # Before reaping the guardian: a failure here must leave its PID
                # valid for signalling the group again on retry.
                self._memory_cgroup.kill_and_remove(timeout=3 if verify else 1)
                if self._memory_cgroup.oom_killed():
                    # A background command has no pending tool result to report this in.
                    sys_operation_logger.warning("Shell execution was stopped for lack of memory (group %s)",
                                                 self._guardian.pid)
            self._guardian.wait(timeout=3)
            if self._guardian.stdin is not None:
                self._guardian.stdin.close()
            self._closed = True


def process_tree_ownership_enabled() -> bool:
    """Return whether local commands may run in an owned process tree."""
    return os.name == "nt" or os.getenv("JW_START_NEW_SESSION", "true").strip().lower() not in {
        "0", "false", "no", "off",
    }


def check_resource_limits_supported(limits: ShellResourceLimits) -> None:
    """Reject a limit this platform cannot enforce, instead of ignoring it."""
    linux = sys.platform.startswith(("linux", "ohos"))
    if limits.process_address_space_bytes is not None and not linux:
        raise OSError("process_address_space_bytes is only supported on Linux")
    if limits.tree_memory_bytes is not None and os.name != "nt":
        if not linux:
            raise OSError("tree_memory_bytes is only supported on Linux and Windows")
        if not limits.cgroup_parent:
            raise OSError("tree_memory_bytes requires cgroup_parent on Linux")


def create_process_owner(limits: ShellResourceLimits | None = None) -> ProcessOwner | None:
    """Create the owner; a tree limit needs one even when ownership is disabled."""
    tree_memory = limits.tree_memory_bytes if limits is not None else None
    if tree_memory is None and not process_tree_ownership_enabled():
        return None
    if os.name == "nt":
        from openjiuwen.core.sys_operation._windows_process_job import WindowsProcessJob

        return WindowsProcessJob(tree_memory)
    if tree_memory is None:
        return PosixProcessOwner()
    cgroup = MemoryCgroup(limits.cgroup_parent, tree_memory)
    try:
        return PosixProcessOwner(cgroup)
    except BaseException:
        cgroup.kill_and_remove(timeout=1)
        raise
