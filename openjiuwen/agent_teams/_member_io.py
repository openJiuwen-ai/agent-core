# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Cancellation boundary for member visibility preparation and claim rollback."""

import asyncio
from collections.abc import Coroutine
from typing import Any, TypeVar

_T = TypeVar("_T")


class MemberPreparationCancelled(asyncio.CancelledError):
    """In-process setup was cancelled before a teammate handle existed."""


async def finish_member_io(operation: Coroutine[Any, Any, _T]) -> _T:
    """Drain an owned write before releasing the member claim, even on repeated cancellation."""
    task = asyncio.create_task(operation)
    cancelled = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            cancelled = exc
        except Exception:
            break
    if cancelled is not None:
        if not task.cancelled():
            task.exception()
        raise cancelled
    return task.result()
