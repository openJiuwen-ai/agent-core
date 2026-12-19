# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Close a model stream early without letting a failed close hide why it ended."""

from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from openjiuwen.core.common.logging import llm_logger


@asynccontextmanager
async def closing_quietly(stream: Any) -> AsyncIterator[Any]:
    """Like ``contextlib.aclosing``, but a failure while closing is only logged.

    The stream is closed when the block ends, even early (an error, a
    cancellation, or a reader that stopped), so its HTTP response is released
    at once instead of at garbage collection. As in ``Model.stream``, a failure
    while closing is logged, so it can't replace the error or cancellation that
    ended the block. A stream without ``aclose()`` is used as is.
    """
    try:
        yield stream
    finally:
        close = getattr(stream, "aclose", None)
        if callable(close):
            try:
                await close()
            except Exception as exc:
                llm_logger.warning("Failed to close the model stream: %s", exc)
