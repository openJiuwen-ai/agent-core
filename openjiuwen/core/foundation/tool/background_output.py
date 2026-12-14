# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Execution-local shell output and controlled background result storage."""

from __future__ import annotations

import asyncio
import os
import stat
import tempfile
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO


@dataclass
class ToolExecutionContext:
    """Shared with the single invocation task across foreground handoff."""

    max_bytes: int
    excerpt_chars: int
    detached: bool = False
    truncated: bool = False
    encoding: str = "utf-8"
    exit_code: int | None = None
    timed_out: bool = False
    has_shell_output: bool = False
    stdout: bytearray = field(default_factory=bytearray)
    stderr: bytearray = field(default_factory=bytearray)
    tails: dict[str, bytearray] = field(default_factory=dict)
    overflow: dict[str, BinaryIO] = field(default_factory=dict)
    overflow_bytes: int = 0
    spill_limited: set[str] = field(default_factory=set)
    spill_errors: set[str] = field(default_factory=set)
    release_foreground_process: Callable[[], bool] | None = None
    started: asyncio.Event | None = None
    started_at: float | None = None
    ownership_decided: asyncio.Event | None = None

    def detach(self) -> None:
        if self.release_foreground_process is not None:
            if not self.release_foreground_process():
                raise RuntimeError("Foreground shell was cancelled before background handoff.")
            self.release_foreground_process = None
        self.detached = True
        if self.ownership_decided is not None:
            self.ownership_decided.set()
        self.close_spools()
        if len(self.stdout) + len(self.stderr) > self.max_bytes:
            self.truncated = True
            del self.stdout[self.max_bytes:]
            stderr_limit = self.max_bytes - len(self.stdout)
            del self.stderr[stderr_limit:]

    def append(self, channel: str, data: bytes) -> None:
        buf = self.stdout if channel == "stdout" else self.stderr
        tail = self.tails.setdefault(channel, bytearray())
        tail.extend(data)
        del tail[: max(0, len(tail) - self.excerpt_chars * 4)]
        remaining = max(0, self.max_bytes - len(self.stdout) - len(self.stderr))
        if len(data) > remaining:
            self.truncated = True
            if not self.detached and channel not in self.spill_errors:
                try:
                    extra = memoryview(data)[remaining:]
                    budget = self.max_bytes - self.overflow_bytes
                    if len(extra) > budget:
                        self.spill_limited.add(channel)
                    if budget:
                        spool = self.overflow.get(channel)
                        if spool is None:
                            spool = self.overflow[channel] = tempfile.TemporaryFile()
                        self.overflow_bytes += spool.write(extra[:budget])
                except OSError:
                    # Continue draining both pipes even if foreground overflow storage is full.
                    self.spill_errors.add(channel)
            data = data[:remaining]
        buf.extend(data)

    def foreground_bytes(self, channel: str) -> bytes | bytearray:
        prefix = self.stdout if channel == "stdout" else self.stderr
        if channel in self.spill_errors:
            return prefix + b"\n[output truncated: temporary storage unavailable]\n"
        spool = self.overflow.get(channel)
        suffix = b""
        if spool is not None:
            spool.seek(0)
            suffix = spool.read(self.max_bytes)
        marker = _TRUNCATED if channel in self.spill_limited else b""
        return prefix + suffix + marker if suffix or marker else prefix

    def close_spools(self) -> None:
        for spool in self.overflow.values():
            spool.close()
        self.overflow.clear()

    def shell_text(self, *, tail: bool = False) -> str:
        out = self.tails.get("stdout", b"") if tail else self.stdout
        err = self.tails.get("stderr", b"") if tail else self.stderr
        parts = [out.decode(self.encoding, errors="replace")] if out else []
        if err:
            parts.append("[stderr]\n" + err.decode(self.encoding, errors="replace"))
        return "\n".join(parts)


current_execution: ContextVar[ToolExecutionContext | None] = ContextVar("managed_tool_execution", default=None)
_TRUNCATED = b"\n[output truncated]\n"


@contextmanager
def _open_output_fd(path, flags, mode, *, dir_fd=None):
    fd = os.open(path, flags, mode, dir_fd=dir_fd)
    try:
        yield fd
    finally:
        os.close(fd)


def write_output(workspace: Path, task_id: str, text: str, limit: int, truncated: bool) -> None:
    """Create a new file beneath a trusted session workspace, without following links."""
    if not task_id or not all(c.isascii() and (c.isalnum() or c == "_") for c in task_id):
        raise ValueError("Invalid background task ID")
    data = text[:limit].encode("utf-8")
    if truncated or len(text) > limit or len(data) > limit:
        marker = _TRUNCATED[:limit]
        prefix = data[: limit - len(marker)].decode("utf-8", errors="ignore")
        data = prefix.encode("utf-8") + marker
    filename = task_id + ".output"
    if os.open in os.supports_dir_fd:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        with ExitStack() as stack:
            parent = stack.enter_context(_open_output_fd(workspace, flags, 0o700))
            for name in (".outputs", "bg_tasks"):
                try:
                    os.mkdir(name, mode=0o700, dir_fd=parent)
                except FileExistsError:
                    pass
                parent = stack.enter_context(_open_output_fd(name, flags, 0o700, dir_fd=parent))
            file_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            fd = stack.enter_context(_open_output_fd(filename, file_flags, 0o600, dir_fd=parent))
            try:
                with os.fdopen(fd, "wb", closefd=False) as stream:
                    stream.write(data)
            except OSError:
                os.unlink(filename, dir_fd=parent)
                raise
        return
    directory = workspace
    for name in (".outputs", "bg_tasks"):
        directory = directory / name
        directory.mkdir(exist_ok=True)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise OSError("Invalid background output directory")
    target = directory / filename
    created = False
    try:
        with target.open("xb") as stream:
            created = True
            stream.write(data)
    except OSError:
        if created:
            target.unlink(missing_ok=True)
        raise
