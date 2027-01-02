# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Invocation-local ownership and output for a runtime-managed shell command."""

import asyncio
import time
from collections.abc import Awaitable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, TypeVar

import anyio

from openjiuwen.core.sys_operation._output_decoder import create_output_decoder
from openjiuwen.core.sys_operation._process_owner import ProcessOwner

if TYPE_CHECKING:
    from openjiuwen.core.sys_operation.sys_operation import SysOperation

_T = TypeVar("_T")


def supports_managed_shell(operation: "SysOperation | None") -> bool:
    """Opt in only the local backend whose process tree the runtime can own."""
    from openjiuwen.core.sys_operation.base import OperationMode
    from openjiuwen.core.sys_operation.local.shell_operation import ShellOperation

    if getattr(operation, "mode", None) != OperationMode.LOCAL:
        return False
    shell = operation.shell()
    # Custom executors can override process creation and bypass ownership.
    return isinstance(shell, ShellOperation) and shell.__class__ is ShellOperation


async def wait_for_cleanup(cleanup: Awaitable[_T]) -> _T:
    """Finish cleanup despite level cancellation or repeated Task.cancel()."""
    task = asyncio.ensure_future(cleanup)
    interrupted = False
    with anyio.CancelScope(shield=True):
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                interrupted = True
        result = task.result()
    if interrupted:
        raise asyncio.CancelledError
    return result


class ManagedShellRun:
    """One owned process and bounded, independently drained channel tails."""

    def __init__(self, excerpt_max_chars: int, *, keep_foreground_output: bool = False) -> None:
        self.started: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        self.started_at: int | None = None
        self._collectors: tuple[asyncio.Task, ...] = ()
        self._foreground: dict[str, list[str]] | None = (
            {"stdout": [], "stderr": []} if keep_foreground_output else None
        )
        self.owner: ProcessOwner | None = None
        # Encoding for output lines that are not valid UTF-8; set by the shell before collect().
        self.fallback_encoding: str | None = None
        self.exit_code: int | None = None
        self.stdout = ""
        self.stderr = ""
        self.truncated = False
        self._limit = max(0, excerpt_max_chars)

    async def _drain(self, stream: asyncio.StreamReader | None, channel: str, encoding: str) -> None:
        if stream is None:
            return
        decoder = create_output_decoder(encoding, self.fallback_encoding)
        while True:
            chunk = await stream.read(65536)
            decoded = decoder.decode(chunk, final=not chunk)
            if decoded:
                if self._foreground is not None:
                    self._foreground[channel].append(decoded)
                self._append_tail(channel, decoded)
            if not chunk:
                return

    def _append_tail(self, channel: str, added: str) -> None:
        text = getattr(self, channel) + added
        self.truncated |= len(text) > self._limit
        setattr(self, channel, text[-self._limit:] if self._limit else "")

    async def collect(self, process: asyncio.subprocess.Process, encoding: str) -> None:
        """Signal readiness after pipes are attached; stop and reap on every exit."""
        self._collectors = (
            asyncio.create_task(self._drain(process.stdout, "stdout", encoding)),
            asyncio.create_task(self._drain(process.stderr, "stderr", encoding)),
            asyncio.create_task(process.wait()),
        )
        try:
            self.started_at = time.time_ns() // 1_000_000
            self.started.set_result(asyncio.get_running_loop().time())
            await asyncio.wait(self._collectors)
            for task in self._collectors:
                task.result()
        finally:
            await wait_for_cleanup(self.close(process, self._collectors))

    @property
    def command_finished(self) -> bool:
        """The process and pipes are done, even if post-processing is still running."""
        return bool(self._collectors) and all(task.done() for task in self._collectors)

    @property
    def keeps_foreground_output(self) -> bool:
        """Whether the result still uses the original foreground render path."""
        return self._foreground is not None

    def discard_foreground_output(self) -> None:
        """Release foreground buffers at handoff without dropping the tails."""
        self._foreground = None

    def result_output(self) -> tuple[str, str]:
        """Return full foreground output, or the bounded tails after handoff."""
        if self._foreground is None:
            return self.stdout, self.stderr
        return "".join(self._foreground["stdout"]), "".join(self._foreground["stderr"])

    def append_stderr(self, text: str) -> None:
        """Add a host notice to both the foreground result and the bounded tail."""
        if self._foreground is not None:
            self._foreground["stderr"].append(text)
        self._append_tail("stderr", text)

    async def close(self, process: asyncio.subprocess.Process, tasks: Sequence[asyncio.Task] = ()) -> None:
        """Close the process tree, drain outstanding readers and reap the command."""
        if not tasks:
            # Cancellation can reach us before the normal reader tasks exist.
            # Reap both pipe transports even in that startup window.
            tasks = (
                asyncio.create_task(self._drain(process.stdout, "stdout", "utf-8")),
                asyncio.create_task(self._drain(process.stderr, "stderr", "utf-8")),
            )
        owner = self.owner
        try:
            if owner is not None:
                await asyncio.to_thread(owner.close)
                self.owner = None
        finally:
            try:
                await asyncio.wait_for(asyncio.gather(*tasks, process.wait(), return_exceptions=True), 5)
            finally:
                self.exit_code = process.returncode

    def excerpt(self) -> tuple[str, bool]:
        """Retain the last characters of each stream within the combined cap."""
        if not self.stdout or not self.stderr:
            return self.stdout or self.stderr, self.truncated
        separator = "\n[stderr]\n"
        available = self._limit - len(separator)
        if len(self.stdout) + len(self.stderr) <= available:
            return self.stdout + separator + self.stderr, self.truncated
        if available < 2:
            return self.stderr, True
        stdout_budget = min(len(self.stdout), max(available // 2, available - len(self.stderr)))
        return self.stdout[-stdout_budget:] + separator + self.stderr[-(available - stdout_budget):], True


_current: ContextVar[tuple[object, asyncio.Task | None, ManagedShellRun] | None] = ContextVar(
    "managed_shell_run", default=None,
)


@contextmanager
def managed_shell_scope(shell: object, run: ManagedShellRun) -> Iterator[None]:
    """Bind only the exact shell instance in the invoking task."""
    token = _current.set((shell, asyncio.current_task(), run))
    try:
        yield
    finally:
        _current.reset(token)


def current_managed_shell(shell: object) -> ManagedShellRun | None:
    """Do not inherit process ownership in auxiliary or nested tasks."""
    active = _current.get()
    if active is not None and active[0] is shell and active[1] is asyncio.current_task():
        return active[2]
    return None
