# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Task-local host adapter for starting local subprocesses."""

from asyncio.subprocess import Process
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any


ProcessFactory = Callable[..., Awaitable[Process]]
LaunchAdapter = Callable[..., Awaitable[Process]]
_launcher: ContextVar[LaunchAdapter | None] = ContextVar("local_process_launcher", default=None)


@contextmanager
def bind_process_launcher(adapter: LaunchAdapter) -> Iterator[None]:
    """Use the host launcher for local process creation in this tool call."""
    token = _launcher.set(adapter)
    try:
        yield
    finally:
        _launcher.reset(token)


def get_process_launcher() -> LaunchAdapter | None:
    """Return the bound launcher, if it owns process startup."""
    return _launcher.get()


async def create_process(factory: ProcessFactory, *args: Any, **kwargs: Any) -> Process:
    """Invoke the host launcher or create an ordinary local subprocess."""
    adapter = get_process_launcher()
    if adapter is None:
        return await factory(*args, **kwargs)
    return await adapter(factory, *args, **kwargs)
