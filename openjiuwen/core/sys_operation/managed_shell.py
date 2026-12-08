# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Invocation-local ownership and output for a runtime-managed shell command."""

import asyncio
import codecs
from collections.abc import Awaitable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TypeVar

import anyio

from openjiuwen.core.sys_operation._process_owner import ProcessOwner

_T = TypeVar("_T")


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

    def __init__(self, excerpt_max_chars: int) -> None:
        self.started: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.owner: ProcessOwner | None = None
        self.exit_code: int | None = None
        self.stdout = ""
        self.stderr = ""
        self.truncated = False
        self._limit = max(0, excerpt_max_chars)

    async def _drain(self, stream: asyncio.StreamReader | None, channel: str, encoding: str) -> None:
        if stream is None:
            return
        decoder = codecs.getincrementaldecoder(encoding)(errors="replace")
        while True:
            chunk = await stream.read(65536)
            text = getattr(self, channel) + decoder.decode(chunk, final=not chunk)
            self.truncated |= len(text) > self._limit
            setattr(self, channel, text[-self._limit:] if self._limit else "")
            if not chunk:
                return

    async def collect(self, process: asyncio.subprocess.Process, encoding: str) -> None:
        """Signal readiness after pipes are attached; stop and reap on every exit."""
        tasks = [
            asyncio.create_task(self._drain(process.stdout, "stdout", encoding)),
            asyncio.create_task(self._drain(process.stderr, "stderr", encoding)),
            asyncio.create_task(process.wait()),
        ]
        try:
            self.started.set_result(None)
            await asyncio.wait(tasks)
            for task in tasks:
                task.result()
        finally:
            await wait_for_cleanup(self.close(process, tasks))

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
