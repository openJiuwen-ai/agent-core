# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Optional host context around the execution of a server-side tool."""

from collections.abc import Callable, Iterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import Any


ToolExecutionFactory = Callable[..., AbstractAsyncContextManager[None]]
_factory: ContextVar[ToolExecutionFactory | None] = ContextVar("tool_execution_factory", default=None)


@contextmanager
def bind_tool_execution_context(factory: ToolExecutionFactory) -> Iterator[None]:
    """Bind the host's execution context in the current agent task."""
    token = _factory.set(factory)
    try:
        yield
    finally:
        _factory.reset(token)


@asynccontextmanager
async def tool_execution_context(*, tool_name: str, inputs: dict[str, Any], session: Any, tool_call_id: str):
    """Enter the host context with the arguments the tool will actually receive."""
    factory = _factory.get()
    if factory is None:
        yield
    else:
        async with factory(tool_name=tool_name, inputs=inputs, session=session, tool_call_id=tool_call_id):
            yield
