# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Optional host launch adapter, scoped to the actual tool execution task."""

from __future__ import annotations

import asyncio
from asyncio.subprocess import Process
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

ProcessFactory = Callable[..., Awaitable[Process]]
LaunchAdapter = Callable[..., Awaitable[Process]]
_adapter: ContextVar[LaunchAdapter | None] = ContextVar("local_process_launch_adapter", default=None)


@contextmanager
def bind_process_launcher(adapter: LaunchAdapter) -> Iterator[None]:
    """Bind in tool.invoke/stream, where tool identity is explicitly available."""
    token = _adapter.set(adapter)
    try:
        yield
    finally:
        _adapter.reset(token)


async def create_process(factory: ProcessFactory, *args: Any, **kwargs: Any) -> Process:
    """Preserve the normal subprocess path unless a host adapter is bound."""
    adapter = _adapter.get()
    from openjiuwen.core.foundation.tool.background_output import current_execution

    launch = factory(*args, **kwargs) if adapter is None else adapter(factory, *args, **kwargs)
    if current_execution.get() is None:
        return await launch
    # Cancellation can arrive after the OS has created the child but before
    # asyncio returns its Process. Keep ownership until it can be reaped.
    pending = asyncio.ensure_future(launch)
    try:
        return await asyncio.shield(pending)
    except asyncio.CancelledError:
        from openjiuwen.core.sys_operation.shell_process_registry import terminate_shell_process

        process = await pending
        terminate_shell_process(process)
        await process.communicate()
        raise
