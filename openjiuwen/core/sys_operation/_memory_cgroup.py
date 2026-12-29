# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""One Linux memory cgroup per shell execution, below a parent delegated by the host."""

from __future__ import annotations

import errno
import os
import signal
import time
from pathlib import Path
from uuid import uuid4


class MemoryCgroup:
    """Cap the total memory of a command and every descendant it creates.

    The command joins through ``procs_path`` before exec; the SDK process never
    joins, so an out-of-memory kill in this group cannot select it.
    """

    def __init__(self, parent: str, limit_bytes: int) -> None:
        root = Path(parent)
        if not root.is_absolute():
            raise OSError(f"cgroup_parent must be an absolute path: {parent}")
        if (root / "memory.limit_in_bytes").exists():
            limit_file = "memory.limit_in_bytes"
            self._events_file = "memory.oom_control"
            # Without the swap cap, an over-limit command would swap instead of stopping.
            optional = {"memory.memsw.limit_in_bytes": limit_bytes}
        elif "memory" in self._read_words(root / "cgroup.subtree_control"):
            limit_file = "memory.max"
            self._events_file = "memory.events"
            optional = {"memory.swap.max": 0, "memory.oom.group": 1}
        else:
            raise OSError(f"The memory controller is not delegated to cgroup_parent {parent}")

        self._path = root / f"jw-shell-{os.getpid()}-{uuid4().hex}"
        self._removed = False
        self._oom_killed = False
        self._path.mkdir()
        try:
            (self._path / limit_file).write_text(str(limit_bytes), encoding="ascii")
            for name, value in optional.items():
                # Swap accounting and group kill depend on the kernel build.
                if (self._path / name).exists():
                    (self._path / name).write_text(str(value), encoding="ascii")
        except OSError:
            self._path.rmdir()
            raise

    @staticmethod
    def _read_words(path: Path) -> list[str]:
        try:
            return path.read_text(encoding="ascii").split()
        except FileNotFoundError:
            return []

    @property
    def procs_path(self) -> str:
        return str(self._path / "cgroup.procs")

    def _read(self, name: str) -> str:
        """Read a control file; the kernel lets others remove the group only once it is empty."""
        if not self._removed:
            try:
                return (self._path / name).read_text(encoding="ascii")
            except FileNotFoundError:
                if self._path.exists():
                    raise
                self._removed = True
        return ""

    def members(self) -> set[int]:
        """Return live members, including those that left the shell's process group."""
        # Members outside this PID namespace are reported as 0 and cannot be signalled.
        return {int(pid) for pid in self._read("cgroup.procs").split()} - {0}

    def oom_killed(self) -> bool:
        """Return whether the kernel killed a member; the answer survives removal.

        This includes kills caused by the parent's limit or by host memory
        exhaustion, which cgroup v1 cannot tell apart from this group's limit.
        """
        if not self._oom_killed:
            for line in self._read(self._events_file).splitlines():
                name, _, value = line.partition(" ")
                if name == "oom_kill" and int(value) > 0:
                    self._oom_killed = True
        return self._oom_killed

    def kill_and_remove(self, *, timeout: float) -> None:
        """Kill remaining members and remove the group; raise so the caller can retry."""
        if self._removed:
            return
        self.oom_killed()
        deadline = time.monotonic() + timeout
        while True:
            # Repeat: a member can fork between listing and signalling.
            for pid in self.members():
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    continue
            try:
                self._path.rmdir()
            except FileNotFoundError:
                break
            except OSError as exc:
                if exc.errno != errno.EBUSY:
                    raise
                if time.monotonic() >= deadline:
                    raise TimeoutError("shell memory cgroup still has active processes") from exc
                time.sleep(0.02)
            else:
                break
        self._removed = True
