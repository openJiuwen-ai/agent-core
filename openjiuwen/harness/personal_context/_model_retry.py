# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Adapt the host's existing model-error rail to PCS model calls."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import Any, cast

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.llm import BaseMessage, Model
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, AgentRail
from openjiuwen.harness.personal_context.status_codes import StatusCode, build_error


ModelRetryFactory = Callable[[], AgentRail | None]


def model_request_error(error: Exception) -> BaseError:
    """Keep the provider error while forbidding content repair and downgrade."""
    if isinstance(error, BaseError):
        details = dict(error.details) if isinstance(error.details, Mapping) else {}
        details["fallback_allowed"] = False
        return build_error(
            error.status, msg=error.message, details=details, cause=error, **error.params,
        )
    return build_error(
        StatusCode.MODEL_CALL_FAILED,
        error_msg=f"model request failed ({type(error).__name__})",
        details={"fallback_allowed": False},
        cause=error,
    )


async def invoke_model(
    model: Model,
    messages: list[BaseMessage],
    retry_factory: ModelRetryFactory | None,
) -> Any:
    """Use a fresh host rail per direct request, including concurrent requests."""
    if retry_factory is None:
        return await model.invoke(messages)
    retry_rail = retry_factory()
    ctx = AgentCallbackContext(agent=cast(Any, None))
    if retry_rail is not None:
        await retry_rail.before_invoke(ctx)
    while True:
        try:
            return await model.invoke(messages)
        except Exception as error:
            ctx.exception = error
            if retry_rail is not None:
                await retry_rail.on_model_exception(ctx)
            retry = ctx.consume_retry_request()
            if retry is None:
                raise model_request_error(error) from error
            await asyncio.sleep(retry.delay_seconds)


async def gather_model_requests(requests: Iterable[Awaitable[Any]]) -> list[Any]:
    """Drain sibling calls before a failed candidate releases its sandbox."""
    tasks = [asyncio.ensure_future(request) for request in requests]
    try:
        return list(await asyncio.gather(*tasks))
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
