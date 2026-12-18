"""Local write_file and foreground Bash adapters for an optional execution scope."""
from __future__ import annotations

import asyncio
import errno
import os
import stat

import aiofiles

from openjiuwen.core.sys_operation.execution_runtime import ProcessLaunch, runtime


def _open_regular(path, flags):
    # Check the opened descriptor once, without waiting for a FIFO peer.
    fd = os.open(path, flags | getattr(os, "O_NONBLOCK", 0), 0o666)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "Captured writes require a regular file", path)
    except BaseException:
        os.close(fd)
        raise
    return fd


async def _await_file_io(job):
    observed = True
    try:
        return await asyncio.shield(job)
    except asyncio.CancelledError as exc:
        observed = job.done() and (job.cancelled() or job.exception() is None)
        runtime.record_error(exc)
        raise
    finally:
        if observed:
            runtime.complete_file_io(job)


async def run_file_io(function, /, *args, **kwargs):
    job = runtime.submit_file_io(function, *args, **kwargs)
    if job is None:
        return function(*args, **kwargs)
    return await _await_file_io(job)


async def read_write_target(path):
    """Read the old contents for a conditional write."""
    if runtime.context(require_open=True) is None:
        return path.read_bytes()

    def read():
        with open(path, "rb", opener=_open_regular) as stream:
            return stream.read()

    # A cancelled preview cannot publish a write, even if the read finishes later.
    return await asyncio.to_thread(read)


async def write_file_bytes(mode, data, *, target_context, lock_stack):
    """Write bytes and finish any staged publication under the same binding."""

    def write():
        with target_context as destination, open(destination, mode, opener=_open_regular) as stream:
            stream.write(data)

    job = runtime.submit_file_io(write, lock_stack=lock_stack)
    if job is None:
        with target_context as destination:
            async with aiofiles.open(destination, mode=mode) as stream:
                await stream.write(data)
    else:
        await _await_file_io(job)


def start_shell_process(args, *, shell, capture, **kwargs):
    argv = (args,) if shell else tuple(args)
    if capture:
        # Resolve the binding in the caller's admitted scheduler step.
        launch = runtime.prepare_process(ProcessLaunch(argv, shell, kwargs))
        argv, shell, kwargs = launch.args, launch.shell, launch.options
    create = asyncio.create_subprocess_shell if shell else asyncio.create_subprocess_exec
    return asyncio.create_task(create(*argv, **kwargs))
